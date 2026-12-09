import json
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from posthog.schema import QuerySchemaRoot

from posthog.api.services import query as query_service
from posthog.api.services.query import PlannedQuery
from posthog.hogql_queries.apply_dashboard_filters import WRAPPER_NODE_KINDS
from posthog.hogql_queries.query_runner import QueryRunner
from posthog.schema_migrations.upgrade import upgrade

from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.product_analytics.backend.facade.models import Insight, InsightVariable

_BROWSER_CHROME = {"key": "$browser", "type": "event", "operator": "exact", "value": ["Chrome"]}
_BROWSER_FIREFOX = {"key": "$browser", "type": "event", "operator": "exact", "value": ["Firefox"]}
_OS_MAC = {"key": "$os", "type": "event", "operator": "exact", "value": ["Mac OS X"]}


def _hogql(**filters: Any) -> dict:
    return {
        "kind": "DataVisualizationNode",
        "source": {
            "kind": "HogQLQuery",
            "query": "select count() from events where {filters}",
            "filters": {"properties": [_BROWSER_CHROME], **filters},
        },
        "chartSettings": {},
        "tableSettings": {},
    }


_CASE_NAMES = (
    "no_dashboard",
    "dashboard_filters",
    "legacy_group_properties",
    "tile_override_replaces_insight_property",
    "request_filters_override",
    "request_filters_override_without_dashboard",
    "filter_test_accounts_as_string",
    "filter_test_accounts_as_number",
    "cohort_id_as_float",
    "sql_dashboard_variables",
    "sql_request_variables_override",
    "sql_null_variable_override",
    "sql_stale_variable_id",
    "sql_stale_code_name",
    "sql_dashboard_filters_and_variables",
)


def _validated_source(query: dict) -> dict:
    query = upgrade(query)
    while query["kind"] in WRAPPER_NODE_KINDS:
        query = query["source"]
    return QuerySchemaRoot.model_validate(query).root.model_dump()


class TestInsightQueryMatchesTheQueryRun(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.variable = InsightVariable.objects.create(
            team=self.team, name="Event name", code_name="event_name", default_value="$pageview", type="String"
        )

    def _sql(self, variable_key: str | None = None, code_name: str = "event_name") -> dict:
        key = variable_key or str(self.variable.id)
        return {
            "kind": "DataVisualizationNode",
            "source": {
                "kind": "HogQLQuery",
                "query": "select count() from events where event = {variables.event_name}",
                "variables": {key: {"code_name": code_name, "variableId": key}},
            },
            "chartSettings": {},
            "tableSettings": {},
        }

    def _variable(self, **fields: Any) -> dict:
        return {str(self.variable.id): {"code_name": "event_name", "variableId": str(self.variable.id), **fields}}

    def _cases(self) -> dict[str, dict[str, Any]]:
        return {
            "no_dashboard": {"query": _hogql(), "on_dashboard": False},
            "dashboard_filters": {
                "query": _hogql(),
                "dashboard_filters": {"date_from": "-14d", "properties": [_OS_MAC]},
            },
            "legacy_group_properties": {
                "query": _hogql(),
                "dashboard_filters": {"properties": {"type": "AND", "values": [{"type": "AND", "values": [_OS_MAC]}]}},
            },
            "tile_override_replaces_insight_property": {
                "query": _hogql(),
                "dashboard_filters": {"date_from": "-14d"},
                "tile_overrides": {"properties": [_BROWSER_FIREFOX]},
            },
            "request_filters_override": {
                "query": _hogql(),
                "dashboard_filters": {"date_from": "-14d"},
                "params": {"filters_override": json.dumps({"date_from": "-7d", "interval": "week"})},
            },
            "request_filters_override_without_dashboard": {
                "query": _hogql(),
                "on_dashboard": False,
                "params": {"filters_override": json.dumps({"date_from": "-7d", "properties": [_OS_MAC]})},
            },
            "filter_test_accounts_as_string": {
                "query": _hogql(filterTestAccounts="true"),
                "dashboard_filters": {"date_from": "-14d"},
            },
            "filter_test_accounts_as_number": {
                "query": _hogql(),
                "dashboard_filters": {"filterTestAccounts": 1},
            },
            "cohort_id_as_float": {
                "query": _hogql(),
                "dashboard_filters": {"properties": [{"key": "id", "type": "cohort", "value": 7.0}]},
            },
            "sql_dashboard_variables": {
                "query": self._sql(),
                "dashboard_variables": self._variable(value="$autocapture"),
            },
            "sql_request_variables_override": {
                "query": self._sql(),
                "params": {"variables_override": json.dumps(self._variable(value="$identify"))},
            },
            "sql_null_variable_override": {
                "query": self._sql(),
                "dashboard_variables": self._variable(value=None, isNull=True),
            },
            "sql_stale_variable_id": {
                "query": self._sql(variable_key="00000000-0000-0000-0000-000000000000"),
                "dashboard_variables": self._variable(value="$autocapture"),
            },
            "sql_stale_code_name": {
                "query": self._sql(code_name="renamed_since"),
                "dashboard_variables": self._variable(value="$autocapture"),
            },
            "sql_dashboard_filters_and_variables": {
                "query": self._sql(),
                "dashboard_filters": {"date_from": "-14d"},
                "dashboard_variables": self._variable(value="$autocapture"),
            },
        }

    @parameterized.expand([(name,) for name in _CASE_NAMES])
    def test_returned_query_is_the_query_the_result_ran(self, case_name: str) -> None:
        case = self._cases()[case_name]
        insight = Insight.objects.create(team=self.team, query=case["query"])
        params: dict[str, str] = dict(case.get("params", {}))
        if case.get("on_dashboard", True):
            dashboard = Dashboard.objects.create(
                team=self.team,
                filters=case.get("dashboard_filters", {}),
                variables=case.get("dashboard_variables"),
            )
            DashboardTile.objects.create(
                dashboard=dashboard, insight=insight, filters_overrides=case.get("tile_overrides")
            )
            params["from_dashboard"] = str(dashboard.pk)

        run_queries: list[dict] = []
        run_query_runner = query_service._run_query_runner
        run_planned_query = query_service.run_planned_query

        def record_unplanned(query_runner: QueryRunner, **kwargs: Any) -> Any:
            response = run_query_runner(query_runner, **kwargs)
            run_queries.append(query_runner.query.model_dump())
            return response

        def record_planned(planned: PlannedQuery, **kwargs: Any) -> Any:
            run_queries.append(planned.query_runner.query.model_dump())
            return run_planned_query(planned, **kwargs)

        with (
            patch.object(query_service, "_run_query_runner", side_effect=record_unplanned),
            patch("posthog.caching.calculate_results.run_planned_query", side_effect=record_planned),
        ):
            response = self.client.get(f"/api/environments/{self.team.id}/insights/{insight.pk}/", data=params)

        assert response.status_code == 200, response.json()
        (run_query,) = run_queries
        assert _validated_source(response.json()["query"]) == run_query

    @parameterized.expand([("filters_override",), ("variables_override",)])
    def test_malformed_override_is_a_bad_request(self, param: str) -> None:
        insight = Insight.objects.create(team=self.team, query=_hogql())
        dashboard = Dashboard.objects.create(team=self.team, filters={"date_from": "-7d"})
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response = self.client.get(
            f"/api/environments/{self.team.id}/insights/{insight.pk}/",
            data={"from_dashboard": str(dashboard.pk), param: "{"},
        )

        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == param
