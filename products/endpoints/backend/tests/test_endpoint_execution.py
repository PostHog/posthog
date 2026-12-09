from datetime import timedelta
from typing import Any

from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    NonAtomicBaseTest,
    _create_event,
    flush_persons_and_events,
)
from unittest import mock

from django.core.cache import cache
from django.db import InterfaceError, OperationalError
from django.test import SimpleTestCase
from django.utils import timezone

import psycopg
from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from posthoganalytics.contexts import get_tags
from prometheus_client import REGISTRY
from rest_framework import status
from rest_framework.response import Response

from posthog.schema import EventsNode, TrendsQuery

from posthog.hogql.constants import LimitContext
from posthog.hogql.errors import ExposedHogQLError

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import AccessMethod, Product, get_query_tags
from posthog.errors import (
    CHQueryErrorNoCommonType,
    CHQueryErrorNotAnAggregate,
    CHQueryErrorUnknownIdentifier,
    CHQueryErrorUnknownTable,
    CHQueryErrorUnsupportedMethod,
    InternalCHQueryError,
    clickhouse_error_message,
    error_code_from_type,
    wrap_clickhouse_query_error,
)
from posthog.exceptions import APIQueriesBudgetExceeded, ClickHouseAtCapacity

from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
from products.endpoints.backend.logic.execution import (
    EndpointExecutionService,
    _emit_endpoint_failure_signal,
    access_method_stamps_execution,
)
from products.endpoints.backend.models import Endpoint
from products.endpoints.backend.tests.conftest import create_endpoint_with_version
from products.product_analytics.backend.facade.models import InsightVariable
from products.warehouse_sources.backend.facade.models import DataWarehouseTable


def _django_pg_error(sqlstate: str) -> OperationalError:
    # Django re-raises its own wrapper `from` the psycopg error, so the SQLSTATE the server
    # reported sits on the cause rather than on the Django exception.
    error = OperationalError("database error")
    error.__cause__ = psycopg.errors.lookup(sqlstate)("database error")
    return error


class TestEndpointExecution(ClickhouseTestMixin, APIBaseTest):
    """
    Tests for the endpoint execution API.

    Design principles:
    1. `variables` is the preferred mechanism for passing dynamic values
    2. API behavior is consistent regardless of query type (HogQL vs Insight)
    3. API behavior is consistent regardless of materialization status
    4. `date_from` and `date_to` are magic variables for insight endpoints
    5. `query_override` is not allowed
    6. `filters_override` is deprecated but supported for insight endpoints (not HogQL)
    7. Unknown variables cause errors
    """

    def setUp(self):
        super().setUp()

        # Create test events
        for event_name in ["$pageview", "$pageleave"]:
            for day in range(1, 11):
                _create_event(
                    event=event_name,
                    distinct_id="user1",
                    team=self.team,
                    timestamp=f"2026-01-{day:02d} 12:00:00",
                    properties={"$browser": "Chrome" if day % 2 == 0 else "Safari", "$os": "Mac"},
                )

        flush_persons_and_events()

        # Create variables for reuse
        self.event_name_var = InsightVariable.objects.create(
            team=self.team,
            name="Event Name",
            code_name="event_name",
            type=InsightVariable.Type.STRING,
            default_value="$pageview",
        )

        self.v2_dag_ids_patcher = mock.patch(
            "products.data_modeling.backend.schedule.get_v2_scheduled_dag_ids",
            side_effect=lambda candidate_dag_ids=None, **_kwargs: set(candidate_dag_ids or []),
        )
        self.v2_dag_ids_patcher.start()

    def tearDown(self):
        self.v2_dag_ids_patcher.stop()
        super().tearDown()

    def _materialize_endpoint(self, endpoint, table_name: str | None = None):
        """Helper to enable materialization and set up a completed materialized table."""
        flush_persons_and_events()

        # Enable materialization via API
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        # Set up materialized table as completed
        version = endpoint.versions.first()
        version.refresh_from_db()
        saved_query = version.saved_query
        assert saved_query is not None

        saved_query.status = DataWarehouseSavedQuery.Status.COMPLETED
        saved_query.last_run_at = timezone.now()
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name=table_name or endpoint.name,
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern=f"s3://test-bucket/{table_name or endpoint.name}",
        )
        saved_query.save()

        return saved_query

    # =========================================================================
    # NON-MATERIALIZED HOGQL ENDPOINTS
    # =========================================================================

    def test_hogql_endpoint_executes_with_default_variable(self):
        endpoint = create_endpoint_with_version(
            name="hogql_with_default",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should count only $pageview events (10 events)
        self.assertEqual(response.json()["results"][0][0], 10)

    @parameterized.expand(
        [
            (
                "hogql",
                "HogQL column `missing_property` could not be resolved",
                None,
                "HogQL column `missing_property` could not be resolved",
                None,
                False,
            ),
            (
                "clickhouse",
                "DB::Exception: There is no supertype for types String, UInt64 because some of them are String/FixedString and some of them are not\nStack trace: internal frame",
                "no_common_type",
                "There is no supertype for types String, UInt64",
                "Stack trace",
                False,
            ),
            (
                "materialized_clickhouse",
                "DB::Exception: Column `value` is not under aggregate function and not in GROUP BY keys",
                "not_an_aggregate",
                "Column `value` is not under aggregate function",
                None,
                True,
            ),
        ]
    )
    def test_exposed_query_errors_return_safe_detail(
        self,
        _name: str,
        message: str,
        code_name: str | None,
        expected_detail: str,
        forbidden_detail: str | None,
        is_materialized: bool,
    ):
        endpoint = create_endpoint_with_version(
            name=f"{_name}_safe_error",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT count() FROM events"},
            created_by=self.user,
            is_active=True,
        )
        error: Exception
        if code_name == "not_an_aggregate":
            error = CHQueryErrorNotAnAggregate(message, code=215, code_name=code_name)
        elif code_name:
            error = CHQueryErrorNoCommonType(message, code=386, code_name=code_name)
        else:
            error = ExposedHogQLError(message)

        if is_materialized:
            self._materialize_endpoint(endpoint)

        with (
            mock.patch("products.endpoints.backend.logic.execution.process_query_model", side_effect=error),
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
            mock.patch(
                "products.endpoints.backend.logic.execution._emit_endpoint_failure_signal"
            ) as mock_failure_signal,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn(expected_detail, detail)
        self.assertNotIn("Query execution failed.", detail)
        if forbidden_detail:
            self.assertNotIn(forbidden_detail, detail)
        mock_capture.assert_not_called()
        mock_failure_signal.assert_not_called()

    def test_budget_refusal_does_not_count_as_an_endpoint_error(self):
        endpoint = create_endpoint_with_version(
            name="budget_refused",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT count() FROM events"},
            created_by=self.user,
            is_active=True,
        )

        with (
            mock.patch(
                "products.endpoints.backend.logic.execution.process_query_model",
                side_effect=APIQueriesBudgetExceeded(wait=120),
            ),
            mock.patch("products.endpoints.backend.logic.execution.ENDPOINT_EXECUTION_TOTAL") as mock_counter,
            mock.patch("products.endpoints.backend.logic.execution._emit_endpoint_failure_signal") as mock_signal,
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        mock_counter.labels.assert_not_called()
        mock_signal.assert_not_called()
        mock_capture.assert_not_called()

    @parameterized.expand(
        [
            ("concurrency", ConcurrencyLimitExceeded("too many"), "concurrency", "5"),
            ("read_budget", APIQueriesBudgetExceeded(wait=120), "read_budget", "120"),
        ]
    )
    def test_query_refusal_records_reason_and_sends_one_event_per_window(
        self, _name, error, expected_reason, expected_retry_after
    ):
        cache.clear()
        endpoint = create_endpoint_with_version(
            name=f"refused_{expected_reason}",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT count() FROM events"},
            created_by=self.user,
            is_active=True,
        )
        labels = {"scope": expected_reason, "reason": expected_reason}
        before = REGISTRY.get_sample_value("posthog_endpoint_rate_limited_total", labels) or 0
        url = f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/"

        with (
            mock.patch("products.endpoints.backend.logic.execution.process_query_model", side_effect=error),
            mock.patch("products.endpoints.backend.logic.rate_limit_signal.posthoganalytics.capture") as mock_capture,
        ):
            for _ in range(2):
                response = self.client.post(url, {}, format="json")
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                self.assertEqual(response["Retry-After"], expected_retry_after)

        self.assertEqual(REGISTRY.get_sample_value("posthog_endpoint_rate_limited_total", labels), before + 2)
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "endpoint rate limited"]
        self.assertEqual(len(events), 1)
        properties = events[0].kwargs["properties"]
        self.assertEqual(
            {k: properties[k] for k in ("team_id", "endpoint_name", "endpoint_version", "reason")},
            {
                "team_id": self.team.id,
                "endpoint_name": endpoint.name,
                "endpoint_version": 1,
                "reason": expected_reason,
            },
        )

    @parameterized.expand(
        [
            ("missing_column", 8, False),
            ("missing_table_column", 16, False),
            ("cannot_parse_datetime", 41, False),
            ("cannot_parse_number", 72, False),
            ("no_common_type", 386, False),
        ]
    )
    def test_customer_input_errors_skip_error_tracking(self, _name: str, code: int, expect_capture: bool):
        endpoint = create_endpoint_with_version(
            name=f"{_name}_capture",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT count() FROM events"},
            created_by=self.user,
            is_active=True,
        )
        error = wrap_clickhouse_query_error(ServerException("DB::Exception: bad value", code=code))

        with (
            mock.patch("products.endpoints.backend.logic.execution.process_query_model", side_effect=error),
            mock.patch("products.endpoints.backend.logic.execution._emit_endpoint_failure_signal") as mock_signal,
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(mock_capture.called, expect_capture)
        self.assertEqual(mock_signal.called, expect_capture)

    def test_capacity_error_preserves_retry_after(self):
        endpoint = create_endpoint_with_version(
            name="at_capacity",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT count() FROM events"},
            created_by=self.user,
            is_active=True,
        )
        error = ClickHouseAtCapacity()
        error.wait = 37

        with mock.patch("products.endpoints.backend.logic.execution.process_query_model", side_effect=error):
            response = self.client.post(
                f"/api/projects/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(
            response.json(),
            {
                "type": "server_error",
                "code": "query_capacity",
                "detail": (
                    "Queries are momentarily at capacity — please retry shortly. For consistently heavy "
                    "endpoints, materialize to run on dedicated endpoint compute that isn't affected by shared query load."
                ),
                "attr": None,
            },
        )
        self.assertEqual(response.get("Retry-After"), "37")

    def test_hogql_endpoint_executes_with_variable_override(self):
        endpoint = create_endpoint_with_version(
            name="hogql_var_override",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"event_name": "$pageleave"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should count only $pageleave events (10 events)
        self.assertEqual(response.json()["results"][0][0], 10)

    def test_hogql_endpoint_rejects_unknown_variable(self):
        endpoint = create_endpoint_with_version(
            name="hogql_unknown_var",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"nonexistent_var": "value"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("nonexistent_var", response.json()["detail"])

    def test_hogql_endpoint_rejects_query_override(self):
        endpoint = create_endpoint_with_version(
            name="hogql_no_override",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"query_override": {"query": "SELECT 2"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "query_override")

    def test_hogql_endpoint_rejects_filters_override(self):
        endpoint = create_endpoint_with_version(
            name="hogql_no_filters",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"filters_override": {"date_from": "2026-01-01"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Not allowed for HogQL endpoints. Use variables instead.", response.json()["detail"])

    # =========================================================================
    # NON-MATERIALIZED INSIGHT ENDPOINTS
    # =========================================================================

    def test_insight_endpoint_executes_with_defaults(self):
        endpoint = create_endpoint_with_version(
            name="trends_default",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("results", response.json())

    def test_insight_endpoint_accepts_date_from_variable(self):
        endpoint = create_endpoint_with_version(
            name="trends_date_from",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={
                    "date_from": "2026-01-01",
                    "date_to": "2026-01-10",
                },  # Explicit range covering all test events
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # First, get results without date filter to establish baseline (all 10 events)
        response_no_filter = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"refresh": "force"},
            format="json",
        )
        self.assertEqual(response_no_filter.status_code, status.HTTP_200_OK)
        baseline_data = sum(response_no_filter.json()["results"][0]["data"])

        # Now with date_from filter - should have fewer results (days 5-10 only, not 1-10)
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"date_from": "2026-01-05", "date_to": "2026-01-10"}, "debug": True, "refresh": "force"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        # Verify date range was applied in debug output
        self.assertIn("2026-01-05", response_data.get("resolved_date_range", {}).get("date_from", ""))

        # Verify actual filtering occurred - filtered results should be less than baseline
        filtered_data = sum(response_data["results"][0]["data"])
        self.assertLess(filtered_data, baseline_data, "date_from filter should reduce result count")

    def test_insight_endpoint_accepts_date_to_variable(self):
        endpoint = create_endpoint_with_version(
            name="trends_date_to",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={"date_from": "2026-01-01"},  # Fixed start
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # With date_to filter - should limit to days 1-5 only
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"date_from": "2026-01-01", "date_to": "2026-01-05"}, "debug": True, "refresh": "force"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        # Verify date range was applied in debug output
        self.assertIn("2026-01-05", response_data.get("resolved_date_range", {}).get("date_to", ""))

        # Verify results exist - events for days 1-5 should be present
        filtered_data = sum(response_data["results"][0]["data"])
        self.assertGreater(filtered_data, 0, "Should have results for dates 1-5")

    def test_insight_endpoint_rejects_unknown_variable(self):
        endpoint = create_endpoint_with_version(
            name="trends_unknown_var",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"unknown_var": "value"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("unknown_var", response.json()["detail"])

    @parameterized.expand(
        [
            ("query_override", {"query_override": {"interval": "hour"}}, "query_override", None),
            (
                "hogql_breakdown_from_project_secret_key",
                {"filters_override": {"breakdown_filter": {"breakdown_type": "hogql", "breakdown": "1"}}},
                None,
                ["endpoint:read"],
            ),
        ]
    )
    def test_insight_endpoint_rejects_override(self, _name, body, attr, psak_scopes):
        endpoint = create_endpoint_with_version(
            name="trends_no_override",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        headers: dict[str, Any] = {}
        if psak_scopes is not None:
            from products.endpoints.backend.tests.test_endpoint_psak_auth import _make_psak

            token, _ = _make_psak(self.team, label="override-key", scopes=psak_scopes)
            self.client.logout()
            headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            body,
            format="json",
            **headers,
        )

        if attr is None:
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["attr"], attr)

    def test_insight_endpoint_accepts_filters_override_for_backwards_compat(self):
        endpoint = create_endpoint_with_version(
            name="trends_filters_override",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={
                    "date_from": "2026-01-01",
                    "date_to": "2026-01-10",
                },  # Explicit range covering all test events
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # Get baseline without date filter (all 10 events)
        response_baseline = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"refresh": "force"},
            format="json",
        )
        self.assertEqual(response_baseline.status_code, status.HTTP_200_OK)
        baseline_total = sum(response_baseline.json()["results"][0]["data"])

        # Use filters_override to filter by date - should have fewer results (days 5-10)
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"filters_override": {"date_from": "2026-01-05", "date_to": "2026-01-10"}, "refresh": "force"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        filtered_total = sum(response.json()["results"][0]["data"])
        self.assertLess(filtered_total, baseline_total)

    def test_insight_endpoint_filters_override_returns_deprecation_header(self):
        endpoint = create_endpoint_with_version(
            name="trends_deprecation_header",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"filters_override": {"date_from": "2026-01-01"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("X-PostHog-Warn", response.headers)
        self.assertIn("filters_override is deprecated", response.headers["X-PostHog-Warn"])

    def test_insight_endpoint_filters_override_takes_precedence_over_variables(self):
        endpoint = create_endpoint_with_version(
            name="trends_precedence",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={"date_from": "-30d"},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # filters_override uses date_from 2026-01-08 (days 8-10), variables uses 2026-01-02 (days 2-10)
        # If filters_override wins, we should have fewer results
        response_filters = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {
                "filters_override": {"date_from": "2026-01-08"},
                "variables": {"date_from": "2026-01-02"},
                "refresh": "force",
            },
            format="json",
        )
        self.assertEqual(response_filters.status_code, status.HTTP_200_OK)
        filters_total = sum(response_filters.json()["results"][0]["data"])

        # Use only variables with same date to verify
        response_vars = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"date_from": "2026-01-08"}, "refresh": "force"},
            format="json",
        )
        self.assertEqual(response_vars.status_code, status.HTTP_200_OK)
        vars_total = sum(response_vars.json()["results"][0]["data"])

        # Both should have same result since filters_override wins with same date
        self.assertEqual(filters_total, vars_total)

    # =========================================================================
    # MATERIALIZED HOGQL ENDPOINTS
    # =========================================================================

    @parameterized.expand(
        [
            ("number", 424242),
            ("string", "424242"),
        ]
    )
    def test_materialized_hogql_endpoint_filters_by_variable_type(self, _name: str, capture_id: object):
        stored_capture_id = "424242"
        _create_event(
            event="capture",
            distinct_id="user1",
            team=self.team,
            timestamp="2026-01-05 12:00:00",
            properties={"capture_id": stored_capture_id},
        )
        flush_persons_and_events()
        capture_id_var = InsightVariable.objects.create(
            team=self.team,
            name="Capture ID",
            code_name="capture_id",
            type=InsightVariable.Type.STRING,
            default_value=stored_capture_id,
        )

        endpoint = create_endpoint_with_version(
            name=f"mat-hogql-var-{_name}",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE properties.capture_id = {variables.capture_id}",
                "variables": {
                    str(capture_id_var.id): {
                        "variableId": str(capture_id_var.id),
                        "code_name": "capture_id",
                        "value": stored_capture_id,
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        inline_response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"capture_id": stored_capture_id}},
            format="json",
        )
        self.assertEqual(inline_response.status_code, status.HTTP_200_OK, inline_response.json())

        saved_query = self._materialize_endpoint(endpoint)
        saved_query.columns = {
            "count()": {"hogql": "IntegerDatabaseField", "clickhouse": "UInt64", "valid": True},
            "capture_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "valid": True},
        }
        saved_query.save(update_fields=["columns"])

        def run_query(_team, query, **_kwargs):
            if (
                query.modifiers
                and query.modifiers.useMaterializedViews
                and stored_capture_id in query.query
                and f"'{stored_capture_id}'" not in query.query
            ):
                raise CHQueryErrorNoCommonType(
                    "There is no supertype for types String, UInt64",
                    code=386,
                    code_name="no_common_type",
                )
            return {"results": inline_response.json()["results"], "columns": ["count()"]}

        with mock.patch("products.endpoints.backend.logic.execution.process_query_model", side_effect=run_query):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"capture_id": capture_id}},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertIs(response.json()["endpoint_materialized"], True)
        self.assertEqual(response.json()["results"], inline_response.json()["results"])

    def test_materialized_hogql_endpoint_selects_only_original_columns(self):
        endpoint = create_endpoint_with_version(
            name="mat_hogql_cols",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"event_name": "$pageview"}},
                format="json",
            )

            mock_exec.assert_called()
            query_sql = mock_exec.call_args[0][0]["query"]["query"]
            # Should select the original column (count()), not * or event_name
            select_part = query_sql.split("FROM")[0]
            self.assertNotIn("*", select_part)
            self.assertNotIn("event_name", select_part.lower())

    def test_materialized_hogql_endpoint_rejects_unknown_variable(self):
        endpoint = create_endpoint_with_version(
            name="mat_hogql_unknown",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Try to filter by a variable that wasn't materialized
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"not_materialized": "value"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not_materialized", response.json()["detail"])

    def test_materialized_hogql_endpoint_requires_variable(self):
        endpoint = create_endpoint_with_version(
            name="mat_hogql_required_var",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Omitting the variable should fail - not return all data
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {},  # No variables provided
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("event_name", response.json()["detail"])
        self.assertIn("required", response.json()["detail"].lower())

    def test_materialized_endpoint_requires_all_variables(self):
        var2 = InsightVariable.objects.create(
            team=self.team,
            name="Browser",
            code_name="browser",
            type=InsightVariable.Type.STRING,
            default_value="Chrome",
        )

        endpoint = create_endpoint_with_version(
            name="mat_hogql_partial_var",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name} AND properties.$browser = {variables.browser}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    },
                    str(var2.id): {
                        "variableId": str(var2.id),
                        "code_name": "browser",
                        "value": "Chrome",
                    },
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Provide only one variable — should fail listing the missing one
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"event_name": "$pageview"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("browser", response.json()["detail"])
        self.assertIn("required", response.json()["detail"].lower())

    def test_materialized_endpoint_requires_all_variables_none_provided(self):
        var2 = InsightVariable.objects.create(
            team=self.team,
            name="Browser2",
            code_name="browser2",
            type=InsightVariable.Type.STRING,
            default_value="Chrome",
        )

        endpoint = create_endpoint_with_version(
            name="mat_hogql_no_vars",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name} AND properties.$browser = {variables.browser2}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    },
                    str(var2.id): {
                        "variableId": str(var2.id),
                        "code_name": "browser2",
                        "value": "Chrome",
                    },
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # No variables at all — should fail listing all required
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn("event_name", detail)
        self.assertIn("browser2", detail)
        self.assertIn("required", detail.lower())

    def test_materialized_hogql_endpoint_direct_refresh_bypasses_materialization(self):
        endpoint = create_endpoint_with_version(
            name="mat_hogql_direct",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # refresh: direct should bypass materialization and run inline
        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"event_name": "$pageview"}, "refresh": "direct"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_inline.assert_called_once()
            mock_materialized.assert_not_called()

    @parameterized.expand([("materialized", True), ("materialization_turned_off", False)])
    def test_materialized_hogql_endpoint_serves_from_table_only_while_view_is_materialized(
        self, _name: str, view_is_materialized: bool
    ):
        endpoint = create_endpoint_with_version(
            name="mat_hogql_flag",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT count() FROM events"},
            created_by=self.user,
            is_active=True,
        )
        saved_query = self._materialize_endpoint(endpoint)
        DataWarehouseSavedQuery.objects.filter(id=saved_query.id).update(is_materialized=view_is_materialized)

        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_materialized.called, view_is_materialized)
        self.assertEqual(mock_inline.called, not view_is_materialized)

    def test_materialized_hogql_endpoint_filters_by_multiple_variables(self):
        var2 = InsightVariable.objects.create(
            team=self.team,
            name="Browser",
            code_name="browser",
            type=InsightVariable.Type.STRING,
            default_value="Chrome",
        )

        endpoint = create_endpoint_with_version(
            name="mat_hogql_multi",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name} AND properties.$browser = {variables.browser}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    },
                    str(var2.id): {
                        "variableId": str(var2.id),
                        "code_name": "browser",
                        "value": "Chrome",
                    },
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"event_name": "$pageleave", "browser": "Safari"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_sql = mock_exec.call_args[0][0]["query"]["query"].lower()
            self.assertIn("event_name", query_sql)
            self.assertIn("$pageleave", query_sql)
            self.assertIn("browser", query_sql)
            self.assertIn("safari", query_sql)

    def test_materialized_hogql_endpoint_filters_by_range_variables(self):
        start_var = InsightVariable.objects.create(
            team=self.team,
            name="Start Date",
            code_name="start_date",
            type=InsightVariable.Type.STRING,
            default_value="2026-01-01",
        )
        end_var = InsightVariable.objects.create(
            team=self.team,
            name="End Date",
            code_name="end_date",
            type=InsightVariable.Type.STRING,
            default_value="2026-01-10",
        )

        endpoint = create_endpoint_with_version(
            name="mat_hogql_range",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE timestamp >= {variables.start_date} AND timestamp < {variables.end_date}",
                "variables": {
                    str(start_var.id): {
                        "variableId": str(start_var.id),
                        "code_name": "start_date",
                        "value": "2026-01-01",
                    },
                    str(end_var.id): {
                        "variableId": str(end_var.id),
                        "code_name": "end_date",
                        "value": "2026-01-10",
                    },
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"start_date": "2026-01-05", "end_date": "2026-01-08"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_sql = mock_exec.call_args[0][0]["query"]["query"].lower()
            self.assertIn("start_date", query_sql)
            self.assertIn("end_date", query_sql)
            # HogQL prints >= as greaterorequals() and < as less()
            self.assertIn("greaterorequals", query_sql)
            self.assertIn("less(", query_sql)

    @parameterized.expand(
        [
            ("bare_aggregate", "count()", "sum(`count()`) AS `count()`"),
            ("aliased_aggregate", "count() AS impressions", "sum(impressions) AS impressions"),
        ]
    )
    def test_materialized_count_with_range_variables_reaggregates(self, _name, select_expr, expected_select):
        """When range variables exist, read-time SQL should re-aggregate with sum()
        and keep the column name the endpoint declares."""
        start_var = InsightVariable.objects.create(
            team=self.team,
            name="Start Timestamp",
            code_name="start_ts",
            type=InsightVariable.Type.STRING,
            default_value="2026-01-01",
        )
        end_var = InsightVariable.objects.create(
            team=self.team,
            name="End Timestamp",
            code_name="end_ts",
            type=InsightVariable.Type.STRING,
            default_value="2026-01-10",
        )
        host_var = InsightVariable.objects.create(
            team=self.team,
            name="Host",
            code_name="host",
            type=InsightVariable.Type.STRING,
            default_value="example.com",
        )

        endpoint = create_endpoint_with_version(
            name="mat_reaggregate",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": f"SELECT {select_expr} FROM events WHERE timestamp >= {{variables.start_ts}} AND timestamp < {{variables.end_ts}} AND properties.$host = {{variables.host}}",
                "variables": {
                    str(start_var.id): {
                        "variableId": str(start_var.id),
                        "code_name": "start_ts",
                        "value": "2026-01-01",
                    },
                    str(end_var.id): {
                        "variableId": str(end_var.id),
                        "code_name": "end_ts",
                        "value": "2026-01-10",
                    },
                    str(host_var.id): {
                        "variableId": str(host_var.id),
                        "code_name": "host",
                        "value": "example.com",
                    },
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"start_ts": "2026-01-05", "end_ts": "2026-01-08", "host": "example.com"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_sql = mock_exec.call_args[0][0]["query"]["query"]
            # Re-aggregation wraps the column with sum(), then aliases it back to the name
            # the endpoint declares, so a typed client can still parse the rows.
            self.assertIn(expected_select, query_sql)
            # Range variable values should be wrapped with toStartOfDay
            self.assertIn("tostartofday", query_sql.lower())

    # =========================================================================
    # MATERIALIZED INSIGHT ENDPOINTS
    # =========================================================================

    @parameterized.expand(
        [
            # (test_name, query_limit, request_limit, expected_limit)
            # When request_limit is provided, the +1 trick is applied for hasMore detection
            ("original_limit_preserved", 50, None, 50),
            ("request_limit_used_when_no_original", None, 25, 26),
            ("request_limit_capped_by_original", 50, 200, 51),
            ("request_limit_lower_than_original", 50, 10, 11),
            ("no_limit_set", None, None, None),
        ]
    )
    def test_materialized_endpoint_limit(self, _name, query_limit, request_limit, expected_limit):
        query_sql = "SELECT event, distinct_id FROM events WHERE event = '$pageview'"
        if query_limit is not None:
            query_sql += f" LIMIT {query_limit}"

        endpoint = create_endpoint_with_version(
            name="mat_hogql_limit",
            team=self.team,
            query={"kind": "HogQLQuery", "query": query_sql},
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            run_data = {}
            if request_limit is not None:
                run_data["limit"] = request_limit

            self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                run_data,
                format="json",
            )

            mock_exec.assert_called()
            query_payload = mock_exec.call_args[0][0]["query"]
            materialized_sql = query_payload["query"].lower()

            if expected_limit is not None:
                assert f"limit {expected_limit}" in materialized_sql
            else:
                assert "\nlimit " not in materialized_sql and " limit " not in materialized_sql

    def test_materialized_insight_endpoint_filters_by_breakdown(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_breakdown",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={"breakdowns": [{"property": "$browser", "type": "event"}]},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Filter by breakdown using actual property name
        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"$browser": "Chrome"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_request_data = mock_exec.call_args[0][0]
            query_sql = query_request_data["query"]["query"].lower()
            # Must use has() for array containment, not = for string equality
            self.assertIn("has(breakdown_value", query_sql)
            self.assertIn("chrome", query_sql)
            # Insight reads are nested on return, so a default row cap would silently drop
            # breakdown values or a compare period instead of reporting hasMore.
            self.assertEqual(mock_exec.call_args.kwargs["limit_context"], LimitContext.SAVED_QUERY)

    def test_materialized_insight_endpoint_filters_by_multiple_breakdowns(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_multi_bd",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={
                    "breakdowns": [
                        {"property": "$browser", "type": "event"},
                        {"property": "$os", "type": "event"},
                    ]
                },
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"$browser": "Chrome", "$os": "Mac"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_request_data = mock_exec.call_args[0][0]
            query_sql = query_request_data["query"]["query"].lower()
            # Multiple breakdowns use array index access on breakdown_value
            self.assertIn("breakdown_value[1]", query_sql)
            self.assertIn("breakdown_value[2]", query_sql)
            self.assertNotIn("has(", query_sql)
            self.assertIn("chrome", query_sql)
            self.assertIn("mac", query_sql)

    def test_materialized_insight_endpoint_filters_by_three_breakdowns(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_triple_bd",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={
                    "breakdowns": [
                        {"property": "$browser", "type": "event"},
                        {"property": "$os", "type": "event"},
                        {"property": "$device_type", "type": "event"},
                    ]
                },
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"$browser": "Chrome", "$os": "Mac", "$device_type": "Desktop"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_request_data = mock_exec.call_args[0][0]
            query_sql = query_request_data["query"]["query"].lower()
            self.assertIn("breakdown_value[1]", query_sql)
            self.assertIn("breakdown_value[2]", query_sql)
            self.assertIn("breakdown_value[3]", query_sql)
            self.assertNotIn("has(", query_sql)
            self.assertIn("chrome", query_sql)
            self.assertIn("mac", query_sql)
            self.assertIn("desktop", query_sql)

    def test_materialized_insight_endpoint_requires_all_multiple_breakdowns(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_multi_bd_req",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={
                    "breakdowns": [
                        {"property": "$browser", "type": "event"},
                        {"property": "$os", "type": "event"},
                    ]
                },
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Only providing one of the two required breakdown variables should fail
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"$browser": "Chrome"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("required", response.json()["detail"].lower())

    def test_materialized_insight_endpoint_rejects_date_variables(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_dates",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"date_from": "2026-01-05", "date_to": "2026-01-08"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("date_from", response.json()["detail"])

    def test_materialized_insight_endpoint_rejects_unknown_breakdown(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_unknown_bd",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={"breakdowns": [{"property": "$browser", "type": "event"}]},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Try to filter by a property that wasn't in the breakdown
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"$os": "Mac"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("$os", response.json()["detail"])

    def test_materialized_insight_endpoint_requires_breakdown_variable(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_required_breakdown",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={"breakdowns": [{"property": "$browser", "type": "event"}]},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Omitting the breakdown variable should fail - not return all breakdown values
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {},  # No variables provided
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("$browser", response.json()["detail"])
        self.assertIn("required", response.json()["detail"].lower())

    def test_materialized_insight_endpoint_accepts_filters_override_instead_of_variable(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_filters_fallback",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={"breakdowns": [{"property": "$browser", "type": "event"}]},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Using filters_override instead of variables should work (backwards compat)
        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"filters_override": {"properties": [{"key": "$browser", "value": "Chrome", "type": "event"}]}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()

    def test_materialized_insight_endpoint_direct_refresh_bypasses_materialization(self):
        endpoint = create_endpoint_with_version(
            name="mat_trends_direct",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_materialized_endpoint", return_value=Response({})
            ) as mock_materialized,
            mock.patch.object(
                EndpointExecutionService, "_execute_inline_endpoint", return_value=Response({})
            ) as mock_inline,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"refresh": "direct"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_inline.assert_called_once()
            mock_materialized.assert_not_called()

    # =========================================================================
    # MATERIALIZATION CONSTRAINTS
    # =========================================================================

    def test_endpoint_with_multiple_variables_can_be_materialized(self):
        var2 = InsightVariable.objects.create(
            team=self.team,
            name="Browser",
            code_name="browser",
            type=InsightVariable.Type.STRING,
            default_value="Chrome",
        )

        endpoint = create_endpoint_with_version(
            name="multi_var_endpoint",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name} AND properties.$browser = {variables.browser}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    },
                    str(var2.id): {
                        "variableId": str(var2.id),
                        "code_name": "browser",
                        "value": "Chrome",
                    },
                },
            },
            created_by=self.user,
            is_active=True,
        )

        self.assertIsNotNone(endpoint.id)

        # Enabling materialization should succeed for multiple equality variables
        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # is_materialized is derived from saved_query.table_id — False until Temporal creates the table
        self.assertFalse(response.json()["is_materialized"])

    def test_endpoint_with_multiple_breakdowns_can_be_materialized(self):
        endpoint = create_endpoint_with_version(
            name="multi_breakdown",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter={
                    "breakdowns": [
                        {"property": "$browser", "type": "event"},
                        {"property": "$os", "type": "event"},
                    ]
                },
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        self.assertIsNotNone(endpoint.id)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/",
            {"is_materialized": True, "data_freshness_seconds": 86400},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["is_materialized"])  # not yet materialized until Temporal runs

    # =========================================================================
    # ENDPOINT EXECUTION WITHOUT VARIABLES (SIMPLE CASES)
    # =========================================================================

    def test_hogql_endpoint_without_variables_executes(self):
        endpoint = create_endpoint_with_version(
            name="simple_hogql",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 42 as answer"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"][0][0], 42)

    def test_insight_endpoint_without_breakdown_executes(self):
        endpoint = create_endpoint_with_version(
            name="simple_trends",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("results", response.json())

    # =========================================================================
    # NON-MATERIALIZED INSIGHT ENDPOINTS WITH BREAKDOWN
    # =========================================================================

    def test_non_materialized_insight_endpoint_accepts_breakdown_variable(self):
        from posthog.schema import Breakdown, BreakdownFilter, BreakdownType

        endpoint = create_endpoint_with_version(
            name="trends_breakdown_filter",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter=BreakdownFilter(breakdowns=[Breakdown(property="$browser", type=BreakdownType.EVENT)]),
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # Breakdown variable should be accepted (not rejected as unknown)
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"$browser": "Chrome"}, "debug": True},
            format="json",
        )

        # Should succeed, not fail with "Unknown variable" error
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        # Verify properties filter was applied
        result = response_data["results"][0] if response_data.get("results") else {}
        if "filter" in result:
            filter_props = result["filter"].get("properties", [])
            self.assertTrue(
                any(p.get("key") == "$browser" and p.get("value") == "Chrome" for p in filter_props),
                "Breakdown property filter should be applied",
            )

    def test_non_materialized_insight_endpoint_accepts_breakdown_and_date_variables(self):
        from posthog.schema import Breakdown, BreakdownFilter, BreakdownType

        endpoint = create_endpoint_with_version(
            name="trends_breakdown_dates",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter=BreakdownFilter(breakdowns=[Breakdown(property="$browser", type=BreakdownType.EVENT)]),
                dateRange={"date_from": "-30d"},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # Filter by both breakdown and date - should be accepted (not rejected)
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {
                "variables": {
                    "$browser": "Chrome",
                    "date_from": "2026-01-05",
                    "date_to": "2026-01-08",
                },
                "debug": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        # Verify date range was applied
        self.assertIn("2026-01-05", response_data.get("resolved_date_range", {}).get("date_from", ""))
        self.assertIn("2026-01-08", response_data.get("resolved_date_range", {}).get("date_to", ""))

        # Verify properties filter was applied
        result = response_data["results"][0] if response_data.get("results") else {}
        if "filter" in result:
            filter_props = result["filter"].get("properties", [])
            self.assertTrue(
                any(p.get("key") == "$browser" and p.get("value") == "Chrome" for p in filter_props),
                "Breakdown property filter should be applied",
            )

    def test_non_materialized_insight_endpoint_accepts_multiple_breakdown_variables(self):
        from posthog.schema import Breakdown, BreakdownFilter, BreakdownType

        endpoint = create_endpoint_with_version(
            name="trends_multi_breakdown_filter",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter=BreakdownFilter(
                    breakdowns=[
                        Breakdown(property="$browser", type=BreakdownType.EVENT),
                        Breakdown(property="$os", type=BreakdownType.EVENT),
                    ]
                ),
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"$browser": "Chrome", "$os": "Mac"}, "debug": True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        result = response_data["results"][0] if response_data.get("results") else {}
        if "filter" in result:
            filter_props = result["filter"].get("properties", [])
            self.assertTrue(
                any(p.get("key") == "$browser" and p.get("value") == "Chrome" for p in filter_props),
                "Browser breakdown property filter should be applied",
            )
            self.assertTrue(
                any(p.get("key") == "$os" and p.get("value") == "Mac" for p in filter_props),
                "OS breakdown property filter should be applied",
            )

    @parameterized.expand(
        [
            (
                "non_empty_value",
                {
                    "properties.$browser": "Chrome",
                    "date_from": "2026-01-05",
                    "date_to": "2026-01-08",
                },
            ),
            ("empty_value", {"properties.$browser": ""}),
        ]
    )
    def test_non_materialized_insight_endpoint_accepts_hogql_breakdown_variable(self, _name, variables):
        from posthog.schema import BreakdownFilter, BreakdownType

        # Legacy single-breakdown format with a HogQL expression.
        endpoint = create_endpoint_with_version(
            name=f"trends_hogql_breakdown_{_name}",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter=BreakdownFilter(
                    breakdown="properties.$browser",
                    breakdown_type=BreakdownType.HOGQL,
                ),
                dateRange={"date_from": "-30d"},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": variables},
            format="json",
        )

        # Before the fix this returned 500 because _variables_to_filters built a
        # HogQLPropertyFilter dict with `operator` set, which fails pydantic's
        # extra="forbid" on DashboardFilter.properties.
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def test_non_materialized_insight_endpoint_rejects_unbuildable_hogql_breakdown_variable(self):
        from posthog.schema import BreakdownFilter, BreakdownType

        # An unparseable HogQL expression stored as the breakdown — parse_expr
        # will raise when _variables_to_filters tries to build a predicate for it.
        # We must reject with 400 rather than silently skipping the filter, which
        # would return unfiltered data (same principle that gates materialized
        # endpoints on having all variables present).
        endpoint = create_endpoint_with_version(
            name="trends_hogql_breakdown_unparseable",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter=BreakdownFilter(
                    breakdown=")garbage(",
                    breakdown_type=BreakdownType.HOGQL,
                ),
                dateRange={"date_from": "-30d"},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {")garbage(": "Chrome"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertIn("breakdown variable", response.json().get("detail", ""))

    # =========================================================================
    # OFFSET-BASED PAGINATION
    # =========================================================================

    @parameterized.expand(
        [
            # (name, sql_limit, req_limit, req_offset, num_result_rows, expected_sql_limit, expected_sql_offset)
            ("first_page", 1000, 100, 0, 101, 101, None),
            ("near_ceiling", 1000, 100, 950, 50, 51, 950),
            ("past_ceiling", 1000, 100, 1100, 0, 0, None),
            ("no_ceiling", None, 100, 0, 101, 101, None),
            ("at_ceiling", 1000, 100, 1000, 0, 0, None),
        ]
    )
    def test_inline_pagination(
        self,
        _name,
        sql_limit,
        req_limit,
        req_offset,
        num_result_rows,
        expected_sql_limit,
        expected_sql_offset,
    ):
        query_sql = "SELECT event, distinct_id FROM events WHERE event = '$pageview'"
        if sql_limit is not None:
            query_sql += f" LIMIT {sql_limit}"

        endpoint = create_endpoint_with_version(
            name="pagination_test",
            team=self.team,
            query={"kind": "HogQLQuery", "query": query_sql},
            created_by=self.user,
            is_active=True,
        )

        fake_results = [{"event": "$pageview", "distinct_id": "user1"}] * num_result_rows

        with mock.patch.object(
            EndpointExecutionService,
            "_execute_query_and_respond",
            return_value=Response({"results": fake_results}),
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"limit": req_limit, "offset": req_offset},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()

            # Verify SQL limit/offset were set correctly
            query_payload = mock_exec.call_args[0][0]["query"]
            sql = query_payload["query"].lower()

            assert f"limit {expected_sql_limit}" in sql, f"Expected LIMIT {expected_sql_limit} in: {sql}"

            if expected_sql_offset is not None:
                assert f"offset {expected_sql_offset}" in sql, f"Expected OFFSET {expected_sql_offset} in: {sql}"
            elif req_offset == 0:
                assert "offset" not in sql, f"Expected no OFFSET in: {sql}"

            # Verify pagination kwarg was passed
            pagination = mock_exec.call_args[1].get("pagination")
            assert pagination is not None
            assert pagination.limit == req_limit
            assert pagination.offset == req_offset

    @parameterized.expand(
        [
            ("truncated_at_default_limit", 150, 100, True),
            ("under_default_limit", 20, 20, False),
        ]
    )
    def test_inline_run_without_limit_reports_has_more(self, _name, num_rows, expected_rows, expected_has_more):
        endpoint = create_endpoint_with_version(
            name="no_limit_has_more",
            team=self.team,
            query={"kind": "HogQLQuery", "query": f"SELECT number FROM numbers({num_rows})"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        data = response.json()
        self.assertEqual(len(data["results"]), expected_rows)
        self.assertEqual(data["hasMore"], expected_has_more)

    def test_inline_pagination_with_variables(self):
        """Pagination on a HogQL query with {variables.*} placeholders must not raise."""
        query_sql = "SELECT event, count() FROM events WHERE event = {variables.event_name} GROUP BY event LIMIT 1000"
        endpoint = create_endpoint_with_version(
            name="pagination_vars_test",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": query_sql,
                "variables": {
                    "event_name": {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )

        fake_results = [{"event": "$pageview", "count()": 10}] * 5

        with mock.patch.object(
            EndpointExecutionService,
            "_execute_query_and_respond",
            return_value=Response({"results": fake_results}),
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"limit": 100, "variables": {"event_name": "$pageview"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            mock_exec.assert_called()

            # The reprinted query must still contain the placeholder
            query_payload = mock_exec.call_args[0][0]["query"]
            sql = query_payload["query"]
            assert "{variables.event_name}" in sql, f"Placeholder lost in: {sql}"
            assert "limit 101" in sql.lower(), f"Expected LIMIT 101 in: {sql}"

    @parameterized.expand(
        [
            # (name, sql_limit, req_limit, req_offset, num_result_rows)
            ("first_page", 1000, 100, 0, 101),
            ("near_ceiling", 1000, 100, 950, 50),
            ("past_ceiling", 1000, 100, 1100, 0),
            ("no_ceiling", None, 100, 0, 101),
        ]
    )
    def test_materialized_pagination(self, _name, sql_limit, req_limit, req_offset, num_result_rows):
        query_sql = "SELECT event, distinct_id FROM events WHERE event = '$pageview'"
        if sql_limit is not None:
            query_sql += f" LIMIT {sql_limit}"

        endpoint = create_endpoint_with_version(
            name="mat_pagination_test",
            team=self.team,
            query={"kind": "HogQLQuery", "query": query_sql},
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        fake_results = [{"event": "$pageview", "distinct_id": "user1"}] * num_result_rows

        with mock.patch.object(
            EndpointExecutionService,
            "_execute_query_and_respond",
            return_value=Response({"results": fake_results}),
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"limit": req_limit, "offset": req_offset},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()

            # Verify pagination kwarg was passed
            pagination = mock_exec.call_args[1].get("pagination")
            assert pagination is not None
            assert pagination.limit == req_limit
            assert pagination.offset == req_offset

    @parameterized.expand(
        [
            ("negative_offset", {"limit": 10, "offset": -1}, "Invalid offset parameter"),
            ("offset_without_limit", {"offset": 10}, "offset requires limit"),
        ]
    )
    def test_pagination_validation_errors(self, _name, run_data, expected_error):
        endpoint = create_endpoint_with_version(
            name="validation_test",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT event FROM events"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            run_data,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(expected_error, response.json()["error"])

    def test_offset_on_insight_endpoint_returns_400(self):
        endpoint = create_endpoint_with_version(
            name="trends_offset_test",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={"date_from": "-30d"},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"limit": 10, "offset": 5},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("only supported for HogQL", str(response.json()))

    # =========================================================================
    # CALENDAR HEATMAP ENDPOINTS
    # =========================================================================

    def test_trends_with_calendar_display_create_and_run(self):
        from posthog.schema import ChartDisplayType, TrendsFilter

        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            trendsFilter=TrendsFilter(display=ChartDisplayType.CALENDAR_HEATMAP),
            dateRange={"date_from": "2026-01-01", "date_to": "2026-01-10"},
        ).model_dump()

        create_response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/",
            {"name": "calendar-heatmap-test", "query": query},
            format="json",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)

        run_response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/calendar-heatmap-test/run/",
            format="json",
        )
        self.assertEqual(run_response.status_code, status.HTTP_200_OK)

    # =========================================================================
    # BREAKDOWN SENTINEL CLEANUP
    # =========================================================================

    @mock.patch("products.endpoints.backend.logic.execution.process_query_model")
    def test_inline_insight_sentinel_null_cleaned_from_breakdown_value(self, mock_process):
        mock_process.return_value = {
            "results": [
                {"breakdown_value": ["Chrome", "$$_posthog_breakdown_null_$$"], "count": 10, "label": "Chrome"},
                {"breakdown_value": "$$_posthog_breakdown_null_$$", "count": 5, "label": "none"},
            ],
            "columns": None,
        }

        endpoint = create_endpoint_with_version(
            name="sentinel-null",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(results[0]["breakdown_value"], ["Chrome", None])
        self.assertIsNone(results[1]["breakdown_value"])

    @mock.patch("products.endpoints.backend.logic.execution.process_query_model")
    def test_inline_insight_sentinel_cleaned_from_label(self, mock_process):
        mock_process.return_value = {
            "results": [
                {
                    "breakdown_value": "Chrome",
                    "count": 10,
                    "label": "Chrome::$$_posthog_breakdown_null_$$",
                },
            ],
            "columns": None,
        }

        endpoint = create_endpoint_with_version(
            name="sentinel-label",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(results[0]["label"], "Chrome::null")

    @mock.patch("products.endpoints.backend.logic.execution.process_query_model")
    def test_hogql_result_sentinel_cleaned_from_breakdown_column(self, mock_process):
        mock_process.return_value = {
            "results": [
                ("Chrome", 10),
                ("$$_posthog_breakdown_null_$$", 5),
            ],
            "columns": ["breakdown_value", "count"],
        }

        endpoint = create_endpoint_with_version(
            name="sentinel-hogql",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT breakdown_value, count() FROM events GROUP BY 1"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(results[0][0], "Chrome")
        self.assertIsNone(results[1][0])

    def test_inline_insight_cleans_other_sentinel_and_alerts(self):
        from posthog.hogql_queries.utils.breakdowns import BREAKDOWN_OTHER_STRING_LABEL

        for event_name in [f"event_{i}" for i in range(30)]:
            _create_event(
                event="$pageview",
                distinct_id="user1",
                team=self.team,
                timestamp="2026-01-05 12:00:00",
                properties={"unique_prop": event_name},
            )
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="no-other-bucket",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={"date_from": "2026-01-01", "date_to": "2026-01-10"},
                breakdownFilter={"breakdown": "unique_prop", "breakdown_type": "event", "breakdown_limit": 5},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        # Patch the limit to a low value so the 30 distinct breakdown values exceed it
        with (
            mock.patch("products.endpoints.backend.materialization_transforms.ENDPOINT_BREAKDOWN_LIMIT", 5),
            mock.patch("products.endpoints.backend.logic.strategies.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"refresh": "force"},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            results = response.json()["results"]
            self.assertGreater(len(results), 0, "Expected non-empty results")

            # Sentinels must be cleaned — no raw sentinel strings in the response
            for row in results:
                bv = row.get("breakdown_value", "")
                label = row.get("label", "")
                self.assertNotEqual(
                    bv, BREAKDOWN_OTHER_STRING_LABEL, f"Found raw other sentinel in breakdown_value: {bv}"
                )
                self.assertNotIn(
                    BREAKDOWN_OTHER_STRING_LABEL, str(label), f"Found raw other sentinel in label: {label}"
                )

            # The "Other" bucket should appear as a cleaned "Other" string
            breakdown_values = [row.get("breakdown_value") for row in results]
            self.assertIn("Other", breakdown_values, "Expected cleaned 'Other' value in results")

            # capture_exception should have been called to alert about the limit being exceeded
            mock_capture.assert_called_once()
            exc = mock_capture.call_args[0][0]
            self.assertIn("exceeded", str(exc))

    # =========================================================================
    # CTE VARIABLE TESTS — API-LEVEL END-TO-END
    # =========================================================================

    def test_hogql_cte_variable_inline_execution(self):
        endpoint = create_endpoint_with_version(
            name="cte_inline",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "WITH cte AS (SELECT count() as cnt, event FROM events WHERE event = {variables.event_name} GROUP BY event) SELECT cnt, event FROM cte",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"event_name": "$pageview"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        # 10 $pageview events, grouped by event
        self.assertEqual(results[0][0], 10)
        self.assertEqual(results[0][1], "$pageview")

    def test_hogql_cte_variable_materialized_execution(self):
        endpoint = create_endpoint_with_version(
            name="cte_materialized",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "WITH cte AS (SELECT count() as cnt, event FROM events WHERE event = {variables.event_name} GROUP BY event) SELECT cnt, event FROM cte",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        with mock.patch.object(
            EndpointExecutionService, "_execute_query_and_respond", return_value=Response({})
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"variables": {"event_name": "$pageview"}},
                format="json",
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_exec.assert_called()
            query_sql = mock_exec.call_args[0][0]["query"]["query"].lower()
            # CTE variable should appear as a WHERE filter on the materialized table
            self.assertIn("event_name", query_sql)
            self.assertIn("$pageview", query_sql)

    def test_hogql_cte_variable_missing_required_variable(self):
        endpoint = create_endpoint_with_version(
            name="cte_missing_var",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "WITH cte AS (SELECT count() as cnt, event FROM events WHERE event = {variables.event_name} GROUP BY event) SELECT cnt, event FROM cte",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        self._materialize_endpoint(endpoint)

        # Call without providing the required variable
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        detail = response.json()["detail"]
        self.assertIn("event_name", detail)
        self.assertIn("required", detail.lower())

    def test_hogql_multiple_ctes_one_with_variable(self):
        endpoint = create_endpoint_with_version(
            name="multi_cte_one_var",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": (
                    "WITH cte1 AS (SELECT count() as cnt FROM events GROUP BY event), "
                    "cte2 AS (SELECT count() as cnt2 FROM events WHERE event = {variables.event_name} GROUP BY event) "
                    "SELECT cnt2 FROM cte2"
                ),
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )

        # Inline execution — verify the variable filters correctly
        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"event_name": "$pageleave"}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        # cte2 filters by event_name, so should return count for $pageleave only
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], 10)

    # =========================================================================
    # METRICS
    # =========================================================================

    def _make_simple_hogql_endpoint(self, name: str, query: str = "SELECT count() FROM events"):
        return create_endpoint_with_version(
            name=name,
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": query,
            },
            created_by=self.user,
            is_active=True,
        )

    def test_execution_metric_records_query_kind_label(self):
        from prometheus_client import REGISTRY

        endpoint = self._make_simple_hogql_endpoint("metric_query_kind")
        labels = {"execution_type": "inline", "query_kind": "hogql", "status": "success"}
        before = REGISTRY.get_sample_value("posthog_endpoint_execution_total", labels) or 0.0

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        after = REGISTRY.get_sample_value("posthog_endpoint_execution_total", labels) or 0.0
        self.assertEqual(after - before, 1.0)

    def test_validation_error_metric_unknown_variable(self):
        from prometheus_client import REGISTRY

        endpoint = create_endpoint_with_version(
            name="metric_unknown_var",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "SELECT count() FROM events WHERE event = {variables.event_name}",
                "variables": {
                    str(self.event_name_var.id): {
                        "variableId": str(self.event_name_var.id),
                        "code_name": "event_name",
                        "value": "$pageview",
                    }
                },
            },
            created_by=self.user,
            is_active=True,
        )
        labels = {"reason": "unknown_variable"}
        before = REGISTRY.get_sample_value("posthog_endpoint_validation_error_total", labels) or 0.0

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"variables": {"nonexistent": "x"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        after = REGISTRY.get_sample_value("posthog_endpoint_validation_error_total", labels) or 0.0
        self.assertEqual(after - before, 1.0)

    def test_hogql_result_rows_metric_observed_on_success(self):
        from prometheus_client import REGISTRY

        endpoint = self._make_simple_hogql_endpoint("metric_result_rows")
        labels = {"execution_type": "inline"}
        before = REGISTRY.get_sample_value("posthog_endpoint_hogql_result_rows_count", labels) or 0.0

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        after = REGISTRY.get_sample_value("posthog_endpoint_hogql_result_rows_count", labels) or 0.0
        self.assertEqual(after - before, 1.0)

    def test_hogql_result_rows_metric_not_observed_for_insight_endpoint(self):
        from prometheus_client import REGISTRY

        endpoint = create_endpoint_with_version(
            name="metric_insight_no_rows",
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")]).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        def total_count() -> float:
            total = 0.0
            for metric in REGISTRY.collect():
                if metric.name != "posthog_endpoint_hogql_result_rows":
                    continue
                for sample in metric.samples:
                    if sample.name.endswith("_count"):
                        total += sample.value
            return total

        before = total_count()

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        after = total_count()
        self.assertEqual(after - before, 0.0)

    def test_cache_outcome_metric_records_miss_on_first_execution(self):
        from prometheus_client import REGISTRY

        endpoint = self._make_simple_hogql_endpoint("metric_cache_outcome")
        labels = {"execution_type": "inline", "query_kind": "hogql", "outcome": "miss"}
        before = REGISTRY.get_sample_value("posthog_endpoint_cache_result_total", labels) or 0.0

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"refresh": "force"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        after = REGISTRY.get_sample_value("posthog_endpoint_cache_result_total", labels) or 0.0
        self.assertEqual(after - before, 1.0)

    def test_cache_outcome_only_uses_hit_or_miss_labels(self):
        from prometheus_client import REGISTRY

        endpoint = self._make_simple_hogql_endpoint("metric_no_stale_served")
        for _ in range(2):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        observed_outcomes: set[str] = set()
        for metric in REGISTRY.collect():
            if metric.name != "posthog_endpoint_cache_result_total":
                continue
            for sample in metric.samples:
                outcome = sample.labels.get("outcome")
                if outcome and sample.value > 0:
                    observed_outcomes.add(outcome)

        self.assertTrue(observed_outcomes.issubset({"hit", "miss"}), f"Unexpected outcomes: {observed_outcomes}")
        self.assertNotIn("stale_served", observed_outcomes)

    def test_disable_materialization_no_op_does_not_increment_counter(self):
        from prometheus_client import REGISTRY

        from products.endpoints.backend.logic.materialization import EndpointMaterializationService

        endpoint = self._make_simple_hogql_endpoint("metric_disable_no_op")
        labels = {"action": "disable", "status": "success"}
        before = REGISTRY.get_sample_value("posthog_endpoint_materialization_event_total", labels) or 0.0

        service = EndpointMaterializationService(self.team, mock.MagicMock())
        service.disable_materialization(endpoint, endpoint.get_version())

        after = REGISTRY.get_sample_value("posthog_endpoint_materialization_event_total", labels) or 0.0
        self.assertEqual(after - before, 0.0)

    @parameterized.expand(
        [
            ("runtime", RuntimeError("synthetic failure")),
            (
                "unknown_identifier",
                CHQueryErrorUnknownIdentifier("DB::Exception: Unknown identifier", code=47),
            ),
            (
                "unsupported_method",
                CHQueryErrorUnsupportedMethod("DB::Exception: Unsupported method", code=1),
            ),
        ]
    )
    def test_inline_endpoint_failure_emits_signal(self, _name: str, boom: Exception):
        """When inline execution raises, we emit a Signal for self-driving diagnostics."""
        endpoint = self._make_simple_hogql_endpoint(f"failure_emits_signal_{_name}")

        with (
            mock.patch("products.endpoints.backend.logic.execution.process_query_model", side_effect=boom),
            mock.patch("products.endpoints.backend.logic.execution._emit_endpoint_failure_signal") as mock_emit,
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"refresh": "force"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        if isinstance(boom, InternalCHQueryError):
            self.assertEqual(response.json()["detail"], clickhouse_error_message(boom))
            self.assertEqual(response.json()["code"], error_code_from_type(boom))
        mock_capture.assert_called_once()
        mock_emit.assert_called_once()
        args, kwargs = mock_emit.call_args
        self.assertEqual(args[0].id, self.team.id)
        self.assertEqual(args[1].name, endpoint.name)
        self.assertIs(args[2], boom)
        self.assertFalse(kwargs["materialized"])

    @parameterized.expand(
        [
            ("inline", False),
            ("materialized", True),
        ]
    )
    def test_endpoint_failure_context_reaches_query_execution(self, _name: str, materialized: bool) -> None:
        query_text = "SELECT 'do-not-capture-this-query' AS value"
        endpoint = (
            self._make_fresh_materialized_endpoint(
                "failure_context_materialized", {"kind": "HogQLQuery", "query": query_text}
            )
            if materialized
            else self._make_simple_hogql_endpoint("failure_context_inline", query=query_text)
        )
        outcomes: list[Response | Exception] = [RuntimeError("query failed")]
        if materialized:
            outcomes.append(Response({"results": [[1]], "columns": ["value"]}))
        contexts: list[dict[str, object]] = []

        def run_query(*_args: object, **_kwargs: object) -> Response:
            contexts.append(get_tags())
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with (
            mock.patch.object(EndpointExecutionService, "_execute_query_and_respond", side_effect=run_query),
            mock.patch("products.endpoints.backend.logic.execution.capture_exception"),
            mock.patch("products.endpoints.backend.logic.execution._emit_endpoint_failure_signal"),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(
            response.status_code,
            status.HTTP_200_OK if materialized else status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
        self.assertTrue(contexts)
        for properties in contexts:
            self.assertEqual(properties["product"], Product.ENDPOINTS)
            self.assertEqual(properties["team_id"], self.team.pk)
            self.assertEqual(properties["endpoint_id"], str(endpoint.id))
            self.assertEqual(properties["endpoint_name"], endpoint.name)
            self.assertEqual(
                properties["$groups"],
                {
                    "organization": str(self.team.organization_id),
                    "project": str(self.team.uuid),
                },
            )
            self.assertNotIn("query", properties)
            self.assertNotIn("variables", properties)
            self.assertNotIn(query_text, repr(properties))

    def test_emit_failure_signal_swallows_errors(self):
        """Signal emission must never mask the original exception."""
        endpoint = self._make_simple_hogql_endpoint("failure_signal_swallow")

        with mock.patch(
            "products.signals.backend.facade.api.emit_signal",
            side_effect=RuntimeError("signal layer exploded"),
        ):
            _emit_endpoint_failure_signal(self.team, endpoint, RuntimeError("original"), materialized=False, version=1)

    def test_endpoint_path_does_not_lazily_load_team(self):
        # endpoint_path must build from the team_id FK column, never a lazy team load. A lazy
        # reload on a dead connection is what turned a single transient Postgres failure into
        # a KeyError/OperationalError cascade during error handling.
        endpoint = self._make_simple_hogql_endpoint("path_no_team_load")
        fresh = Endpoint.objects.get(pk=endpoint.pk)  # team relation not yet cached

        with self.assertNumQueries(0):
            path = fresh.endpoint_path

        self.assertEqual(path, f"/api/projects/{self.team.id}/endpoints/{fresh.name}/run")

    @parameterized.expand(
        [
            # A dropped connection is the infra root cause, so re-reporting it would bury the
            # real error under cascade noise.
            ("connection_dropped", OperationalError("server closed the connection unexpectedly"), False),
            ("connection_failure", _django_pg_error("08006"), False),
            ("admin_shutdown", _django_pg_error("57P01"), False),
            ("connection_closed", InterfaceError("connection already closed"), False),
            # The server answered, so the connection was alive — these are real faults and
            # have to stay visible in error tracking.
            ("statement_timeout", _django_pg_error("57014"), True),
            ("deadlock", _django_pg_error("40P01"), True),
            ("not_a_database_error", RuntimeError("signal layer exploded"), True),
        ]
    )
    def test_emit_failure_signal_capture_by_error_class(self, name, signal_error, expect_captured):
        endpoint = self._make_simple_hogql_endpoint(f"failure_signal_capture_{name}")

        with (
            mock.patch(
                "products.signals.backend.facade.api.emit_signal",
                side_effect=signal_error,
            ),
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
        ):
            # Must not raise — the original error is never masked by the failed emission.
            _emit_endpoint_failure_signal(self.team, endpoint, RuntimeError("original"), materialized=False, version=1)

        self.assertEqual(mock_capture.called, expect_captured)

    def _make_fresh_materialized_endpoint(self, name: str, query: dict):
        """Endpoint whose current version has a fresh, Completed materialization."""
        saved_query = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name=f"{name}_v1",
            query=query,
            is_materialized=True,
            status=DataWarehouseSavedQuery.Status.COMPLETED,
            last_run_at=timezone.now(),
        )
        saved_query.table = DataWarehouseTable.objects.create(
            team=self.team,
            name=f"{name}_v1",
            format=DataWarehouseTable.TableFormat.Parquet,
            url_pattern="s3://test-bucket/path",
        )
        saved_query.save()

        endpoint = create_endpoint_with_version(
            name=name,
            team=self.team,
            query=query,
            created_by=self.user,
            is_active=True,
        )
        version = endpoint.versions.first()
        version.saved_query = saved_query
        version.save()
        return endpoint

    def test_hogql_endpoint_empty_string_in_breakdown_value_column_not_rewritten(self):
        """A HogQL endpoint that happens to emit a column named breakdown_value must not have
        plain empty strings rewritten to null — that rewrite is an insight-materialization artifact."""
        endpoint = create_endpoint_with_version(
            name="hogql-breakdown-col",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT '' AS breakdown_value, 'x' AS other"},
            created_by=self.user,
            is_active=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
            {"refresh": "force"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        results = response.json()["results"]
        self.assertEqual(results[0][0], "", "plain empty string was rewritten to null for a HogQL endpoint")

    def test_breakdown_limit_exceeded_emits_signal(self):
        """When the Other bucket appears (breakdown limit exceeded), a signal should fire."""
        for event_name in [f"event_{i}" for i in range(30)]:
            _create_event(
                event="$pageview",
                distinct_id="user1",
                team=self.team,
                timestamp="2026-01-05 12:00:00",
                properties={"unique_prop": event_name},
            )
        flush_persons_and_events()

        endpoint = create_endpoint_with_version(
            name="limit-signal",
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={"date_from": "2026-01-01", "date_to": "2026-01-10"},
                breakdownFilter={"breakdown": "unique_prop", "breakdown_type": "event", "breakdown_limit": 5},
            ).model_dump(),
            created_by=self.user,
            is_active=True,
        )

        with (
            mock.patch("products.endpoints.backend.materialization_transforms.ENDPOINT_BREAKDOWN_LIMIT", 5),
            mock.patch("products.signals.backend.facade.api.emit_signal", new_callable=mock.AsyncMock) as mock_emit,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/",
                {"refresh": "force"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        breakdown_signal_calls = [
            c for c in mock_emit.call_args_list if c.kwargs.get("source_type") == "endpoint_breakdown_limit_exceeded"
        ]
        self.assertEqual(len(breakdown_signal_calls), 1, "expected a breakdown-limit-exceeded signal")

    @parameterized.expand(
        [
            ("runtime", RuntimeError("materialized table exploded")),
            (
                "unknown_table",
                CHQueryErrorUnknownTable("DB::Exception: Unknown table", code=60, code_name="unknown_table"),
            ),
        ]
    )
    def test_materialized_failure_falls_back_to_inline(self, _name: str, materialized_error: Exception):
        """A materialized execution failure must fall back to inline execution, not 500."""
        endpoint = self._make_fresh_materialized_endpoint(
            f"mat-fallback-{_name}", {"kind": "HogQLQuery", "query": "SELECT count() FROM events"}
        )

        inline_response = Response({"results": [[1]], "columns": ["count()"]})
        outcomes: list[Response | Exception] = [materialized_error, inline_response]
        workloads_seen: list[str | None] = []

        def run_query(*args, **kwargs) -> Response:
            workloads_seen.append(get_query_tags().workload)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with (
            mock.patch.object(
                EndpointExecutionService, "_execute_query_and_respond", side_effect=run_query
            ) as mock_exec,
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
            mock.patch("products.endpoints.backend.logic.execution._emit_endpoint_failure_signal") as mock_signal,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(mock_exec.call_count, 2, "expected materialized attempt then inline fallback")
        self.assertEqual(workloads_seen[0], Workload.ENDPOINTS)
        self.assertNotEqual(
            workloads_seen[1], Workload.ENDPOINTS, "the inline fallback must not run on the endpoints cluster"
        )
        mock_capture.assert_called_once()
        mock_signal.assert_called_once()
        self.assertTrue(mock_signal.call_args.kwargs["materialized"])

    def test_materialized_cache_ttl_derived_from_modeling_jobs(self):
        """v2 DAG runs record success in DataModelingJob but never write saved_query.last_run_at.
        The cache TTL must key on the job, not clamp to 1s off the frozen saved-query timestamp."""
        endpoint = self._make_fresh_materialized_endpoint(
            "v2-cache-ttl", {"kind": "HogQLQuery", "query": "SELECT count() FROM events"}
        )
        version = endpoint.versions.first()
        saved_query = version.saved_query
        saved_query.last_run_at = timezone.now() - timedelta(days=3)
        saved_query.status = None
        saved_query.save()
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.COMPLETED,
            engine=DataModelingJob.Engine.CLICKHOUSE,
            last_run_at=timezone.now() - timedelta(minutes=5),
        )

        with mock.patch.object(
            EndpointExecutionService,
            "_execute_query_and_respond",
            return_value=Response({"results": [[1]], "columns": ["count()"]}),
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        cache_ttl = mock_exec.call_args.kwargs["cache_age_seconds"]
        # data_freshness_seconds=86400, materialized ~5 min ago -> ~86100s remaining
        self.assertGreater(cache_ttl, 80000, f"cache TTL clamped ({cache_ttl}s): freshness read from frozen timestamp")

    def test_materialized_response_transform_receives_the_job_materialization_time(self):
        from products.endpoints.backend.logic.strategies import HogQLEndpointStrategy

        endpoint = self._make_fresh_materialized_endpoint(
            "v2-transform-now", {"kind": "HogQLQuery", "query": "select 1 as n"}
        )
        saved_query = endpoint.versions.first().saved_query
        saved_query.last_run_at = None
        saved_query.status = None
        saved_query.save()
        materialized_at = timezone.now() - timedelta(minutes=5)
        DataModelingJob.objects.create(
            team=self.team,
            saved_query=saved_query,
            status=DataModelingJob.Status.COMPLETED,
            engine=DataModelingJob.Engine.CLICKHOUSE,
            last_run_at=materialized_at,
        )

        flat_response = Response({"results": [[1]], "columns": ["n"]})
        with (
            mock.patch.object(EndpointExecutionService, "_execute_query_and_respond", return_value=flat_response),
            mock.patch.object(
                HogQLEndpointStrategy, "transform_materialized_response", autospec=True
            ) as mock_transform,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_transform.assert_called_once()
        _strategy, _data, _saved_query, passed_at = mock_transform.call_args.args
        self.assertEqual(passed_at, materialized_at)

    @parameterized.expand(
        [
            ("refresh_starts", None),
            # A model with no DAG node cannot be re-materialized, but the caller still has to see
            # the mismatch to fall back inline instead of a failure from the refresh attempt.
            ("refresh_fails", RuntimeError("no node for this saved query")),
        ]
    )
    def test_series_mismatch_falls_back_to_inline(self, _name: str, refresh_error: Exception | None):
        """Series drift triggers re-materialization AND serves the request inline."""
        from products.endpoints.backend.insight_transformers import MaterializedSeriesMismatchError
        from products.endpoints.backend.logic.strategies import InsightEndpointStrategy

        endpoint = self._make_fresh_materialized_endpoint(
            f"mismatch-fallback-{_name.replace('_', '-')}",
            TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange={"date_from": "2026-01-01", "date_to": "2026-01-10"},
            ).model_dump(),
        )

        flat_response = Response({"results": [[0, "2026-01-01", 0]], "columns": ["__series_index", "day", "count"]})
        inline_response = Response({"results": [{"label": "$pageview", "count": 0}]})
        with (
            mock.patch.object(
                EndpointExecutionService,
                "_execute_query_and_respond",
                side_effect=[flat_response, inline_response],
            ) as mock_exec,
            mock.patch.object(
                InsightEndpointStrategy,
                "transform_materialized_response",
                side_effect=MaterializedSeriesMismatchError("series drift"),
            ),
            mock.patch(
                "products.endpoints.backend.logic.execution.materialize_saved_query", side_effect=refresh_error
            ) as mock_trigger,
            mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_trigger.assert_called_once()
        # a read-triggered repair must not clear the suspension of a repeatedly failing model
        self.assertEqual(mock_trigger.call_args.kwargs["resume"], False)
        self.assertEqual(mock_exec.call_count, 2, "expected materialized attempt then inline fallback")
        # A refresh that cannot start must not overwrite the reason the read failed.
        self.assertIsInstance(mock_capture.call_args_list[0].args[0], MaterializedSeriesMismatchError)

    def test_unrecoverable_failure_not_labeled_materialized_fallback(self):
        from prometheus_client import REGISTRY

        endpoint = self._make_fresh_materialized_endpoint(
            "mat-both-fail", {"kind": "HogQLQuery", "query": "SELECT count() FROM events"}
        )
        fallback_labels = {"execution_type": "materialized_fallback", "query_kind": "hogql", "status": "user_error"}
        inline_labels = {"execution_type": "inline", "query_kind": "hogql", "status": "user_error"}
        fallback_before = REGISTRY.get_sample_value("posthog_endpoint_execution_total", fallback_labels) or 0.0
        inline_before = REGISTRY.get_sample_value("posthog_endpoint_execution_total", inline_labels) or 0.0

        with mock.patch.object(
            EndpointExecutionService,
            "_execute_query_and_respond",
            side_effect=[RuntimeError("materialized table exploded"), ExposedHogQLError("Unknown field: bad")],
        ) as mock_exec:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(mock_exec.call_count, 2, "expected materialized attempt then inline retry")

        fallback_after = REGISTRY.get_sample_value("posthog_endpoint_execution_total", fallback_labels) or 0.0
        inline_after = REGISTRY.get_sample_value("posthog_endpoint_execution_total", inline_labels) or 0.0
        self.assertEqual(
            fallback_after - fallback_before, 0.0, "an unrecoverable request must not count as materialized_fallback"
        )
        self.assertEqual(inline_after - inline_before, 1.0)

    def test_exhausted_inline_budget_refuses_the_fallback_run(self):
        from rest_framework.exceptions import Throttled

        endpoint = self._make_fresh_materialized_endpoint(
            "mat-fallback-throttled", {"kind": "HogQLQuery", "query": "SELECT count() FROM events"}
        )

        with (
            mock.patch.object(
                EndpointExecutionService,
                "_execute_query_and_respond",
                side_effect=RuntimeError("materialized table exploded"),
            ) as mock_exec,
            mock.patch(
                "products.endpoints.backend.presentation.views.api.charge_inline_rate",
                side_effect=Throttled(wait=5),
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(mock_exec.call_count, 1, "the inline retry must not run once the inline budget is spent")

    def test_paginating_union_query_counts_as_user_error(self):
        from prometheus_client import REGISTRY

        endpoint = create_endpoint_with_version(
            name="union_limit_test",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS x UNION ALL SELECT 2 AS x"},
            created_by=self.user,
            is_active=True,
        )
        labels = {"execution_type": "inline", "query_kind": "hogql"}
        user_error_before = (
            REGISTRY.get_sample_value("posthog_endpoint_execution_total", {**labels, "status": "user_error"}) or 0.0
        )
        error_before = (
            REGISTRY.get_sample_value("posthog_endpoint_execution_total", {**labels, "status": "error"}) or 0.0
        )

        with mock.patch("products.endpoints.backend.logic.execution.capture_exception") as mock_capture:
            response = self.client.post(
                f"/api/environments/{self.team.id}/endpoints/{endpoint.name}/run/", {"limit": 10}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        user_error_after = (
            REGISTRY.get_sample_value("posthog_endpoint_execution_total", {**labels, "status": "user_error"}) or 0.0
        )
        error_after = (
            REGISTRY.get_sample_value("posthog_endpoint_execution_total", {**labels, "status": "error"}) or 0.0
        )
        self.assertEqual(user_error_after - user_error_before, 1.0)
        self.assertEqual(error_after - error_before, 0.0)
        mock_capture.assert_not_called()


class TestEndpointFailureSignal(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_emit_failure_signal_reaches_workflow_boundary(self):
        """The failure-signal plumbing must make it to the Temporal boundary when the
        org/source gates allow it — anything raising before that is a plumbing bug."""
        from products.endpoints.backend.logic.execution import _emit_endpoint_failure_signal
        from products.signals.backend.models import SignalSourceConfig

        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        endpoint = create_endpoint_with_version(
            name="signal-boundary",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "SELECT 1"},
            created_by=self.user,
            is_active=True,
        )

        SignalSourceConfig.objects.create(
            team=self.team,
            source_product=SignalSourceConfig.SourceProduct.ENDPOINTS,
            source_type=SignalSourceConfig.SourceType.ENDPOINT_EXECUTION_FAILED,
            enabled=True,
        )
        mock_client = mock.AsyncMock()
        with mock.patch(
            "products.signals.backend.facade.api.async_connect", new=mock.AsyncMock(return_value=mock_client)
        ):
            _emit_endpoint_failure_signal(self.team, endpoint, RuntimeError("boom"), materialized=False, version=1)

        self.assertGreaterEqual(mock_client.start_workflow.await_count, 1, "signal never reached the Temporal boundary")


class TestAccessMethodStampsExecution(SimpleTestCase):
    @parameterized.expand(
        [(method.value, method, method != AccessMethod.SHARING_TOKEN) for method in AccessMethod]
        + [("session", None, False)]
    )
    def test_every_automatable_credential_stamps(self, _name, access_method, expected):
        assert access_method_stamps_execution(access_method) is expected
