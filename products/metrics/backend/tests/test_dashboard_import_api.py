import io
import os
import json
import base64
from datetime import datetime, timedelta
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from PIL import Image
from rest_framework import status

from posthog.api.snuffle_proxy import SNUFFLE_API_FEATURE_FLAG
from posthog.models import User

from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.metrics.backend.dashboard_import.catalog import CatalogEntry, MetricCatalog
from products.metrics.backend.dashboard_import.importer import (
    AGENT_MCP_SCOPES,
    IMPORT_STATE_KEY,
    MAX_IMAGE_BYTES,
    _image_for_retry,
)
from products.metrics.backend.facade.api import check_dashboard_import_layout, finalize_dashboard_import
from products.metrics.backend.facade.contracts import MetricPoint, MetricSeries
from products.tasks.backend.models import Task, TaskRun

IMPORTER = "products.metrics.backend.dashboard_import.importer"
WORKFLOW = "products.tasks.backend.temporal.client.execute_task_processing_workflow"
CATALOG = [
    CatalogEntry(name="orders_total", metric_type="sum", unit=""),
    CatalogEntry(name="checkout.duration", metric_type="histogram", unit="s"),
]


def _grafana(*exprs: str, templating: list[dict[str, Any]] | None = None) -> str:
    panels: list[dict[str, Any]] = [
        {"id": 1, "type": "row", "title": "Orders", "gridPos": {"x": 0, "y": 0, "w": 24, "h": 1}}
    ]
    for index, expr in enumerate(exprs, start=2):
        panels.append(
            {
                "id": index,
                "type": "timeseries",
                "title": f"Panel {index}",
                "gridPos": {"x": 0, "y": index * 8, "w": 12, "h": 8},
                "datasource": {"type": "prometheus", "uid": "prom"},
                "targets": [{"refId": "A", "expr": expr}],
            }
        )
    dashboard: dict[str, Any] = {"title": "Orders", "time": {"from": "now-6h"}, "panels": panels}
    if templating:
        dashboard["templating"] = {"list": templating}
    return json.dumps(dashboard)


def _png() -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), color=(30, 30, 30)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


class TestDashboardImportAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        self.url = f"/api/projects/{self.team.id}/metrics/dashboard_imports/"
        self.flags = {"metrics-dashboard-import", SNUFFLE_API_FEATURE_FLAG}
        self.enterContext(
            patch("posthoganalytics.feature_enabled", side_effect=lambda key, *args, **kwargs: key in self.flags)
        )
        self.enterContext(override_settings(SNUFFLE_METRICS_URL="http://snuffle.test"))
        self.workflow = self.enterContext(patch(WORKFLOW))
        self.storage = self.enterContext(patch(f"{IMPORTER}.object_storage"))
        self.stored: dict[str, bytes] = {}
        self.storage.write.side_effect = lambda path, content: self.stored.__setitem__(path, content)
        self.storage.read.side_effect = lambda path, missing_ok=False: (
            self.stored[path].decode() if path in self.stored else None
        )
        self.storage.delete.side_effect = lambda path: self.stored.pop(path, None)
        self.enterContext(
            patch(f"{IMPORTER}.MetricCatalog.load", side_effect=lambda team: MetricCatalog(CATALOG, complete=True))
        )
        self.smoke_run = self.enterContext(
            patch(
                "products.metrics.backend.dashboard_import.validation.run_promql_range",
                return_value=[MetricSeries(labels={}, points=(MetricPoint(time="2026-10-08T10:00:00Z", value=2.0),))],
            )
        )

    def _start(self, **body: Any) -> dict[str, Any]:
        response = self.client.post(self.url, body, format="json")
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return response.json()

    def _finish_run(self, import_id: str, *, run_status: str, output: dict[str, Any] | None) -> None:
        run = TaskRun.objects.get(task_id=import_id)
        run.status = run_status
        run.output = output
        with (
            patch(
                "products.metrics.backend.tasks.tasks.finalize_metrics_dashboard_import.delay",
                side_effect=lambda team_id, task_id: finalize_dashboard_import(team_id=team_id, import_id=task_id),
            ) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            run.save(update_fields=["status", "output"])
        delay.assert_called_once_with(self.team.id, import_id)

    @parameterized.expand(
        [
            ("no_variables", "sum(rate(orders_total[$__rate_interval]))", None, "sum(rate(orders_total))", {}),
            (
                "live_variable",
                'sum(rate(orders_total{job="$job"}[$__rate_interval]))',
                [{"name": "job", "type": "custom", "query": "api,web", "current": {"text": "api", "value": "api"}}],
                'sum(rate(orders_total{job="$job"}))',
                {
                    "metricVariables": [
                        {
                            "name": "job",
                            "source": "custom",
                            "customValues": ["api", "web"],
                            "current": {"values": ["api"]},
                        }
                    ]
                },
            ),
        ]
    )
    def test_imports_matching_panels_at_once_without_an_agent(
        self,
        _name: str,
        expr: str,
        templating: list[dict[str, Any]] | None,
        promql: str,
        variable_filters: dict[str, Any],
    ) -> None:
        with patch(f"{IMPORTER}.report_user_action") as report:
            body = self._start(source="grafana", grafana_json=_grafana(expr, templating=templating))

        started, finished = report.call_args_list
        assert started.args[1] == "metrics dashboard import started"
        assert "$update_person_last_seen_at" not in started.args[2]
        assert finished.args[1] == "metrics dashboard import finished"
        assert finished.args[2]["$update_person_last_seen_at"] is False
        assert finished.args[0].distinct_id == self.user.distinct_id

        assert (body["id"], body["status"], body["error"]) == (None, "completed", None)
        assert body["summary"] == {"total": 2, "imported": 2, "approximated": 0, "failed": 0, "skipped": 0}
        assert "$job" not in self.smoke_run.call_args.args[1]
        dashboard = Dashboard.objects.get(id=body["dashboard_id"])
        assert (dashboard.name, dashboard.filters) == ("Orders", {"date_from": "-6h", **variable_filters})
        tiles = sorted(DashboardTile.objects.filter(dashboard=dashboard), key=lambda tile: tile.layouts["sm"]["y"])
        assert tiles[0].text is not None and tiles[0].text.body == "## Orders"
        assert tiles[1].insight is not None and tiles[1].insight.query == {
            "kind": "MetricsQuery",
            "language": "promql",
            "promql": promql,
            "clauses": [],
            "display": {"type": "line"},
        }
        assert tiles[1].layouts == {"sm": {"x": 0, "y": 1, "w": 6, "h": 3}}
        self.workflow.assert_not_called()

    def test_hides_the_description_of_imported_panels_that_have_one(self) -> None:
        grafana = json.loads(_grafana("sum(rate(orders_total[5m]))", "sum(orders_total)"))
        # Longer than the 400 characters an insight description holds.
        grafana["panels"][1]["description"] = "Orders per second. " * 30

        body = self._start(source="grafana", grafana_json=json.dumps(grafana))

        tiles = DashboardTile.objects.filter(dashboard_id=body["dashboard_id"], insight__isnull=False)
        assert {(tile.insight.name if tile.insight else None, tile.show_description) for tile in tiles} == {
            ("Panel 2", False),
            ("Panel 3", None),
        }

    def test_starts_a_read_only_agent_for_panels_it_cannot_match(self) -> None:
        body = self._start(
            source="grafana",
            grafana_json=_grafana("sum(rate(orders_total[5m]))", "sum(rate(payments_total[5m]))"),
        )

        assert (body["status"], body["dashboard_id"]) == ("running", None)
        task = Task.objects.get(id=body["id"])
        run = TaskRun.objects.get(task=task)
        assert (task.origin_product, task.internal, task.repository) == (Task.OriginProduct.METRICS_IMPORT, True, None)
        assert task.profile == "metrics.dashboard_import"
        assert run.state["pending_dispatch"]["posthog_mcp_scopes"] == AGENT_MCP_SCOPES
        assert "docs-search" in run.state["mcp_exclude_tools"]
        assert {artifact["name"] for artifact in run.artifacts} == {"brief.json"}
        assert run.state["pending_user_artifact_ids"] == [artifact["id"] for artifact in run.artifacts]
        brief = json.loads(self.storage.write.call_args_list[0].args[1])
        assert [panel["key"] for panel in brief["panels_to_convert"]] == ["p3"]
        assert (
            "These metrics do not exist in this project: payments_total."
            in brief["panels_to_convert"][0]["check_error"]
        )
        assert [verdict["key"] for verdict in (task.state or {})[IMPORT_STATE_KEY]["resolved"]] == ["p1", "p2"]

    def test_builds_the_dashboard_once_from_the_agent_answer(self) -> None:
        grafana = json.loads(
            _grafana("sum(rate(orders_total[5m]))", "rate(payments_total[5m])", "rate(refunds_total[5m])")
        )
        grafana["panels"][3]["gridPos"] = {"x": 12, "y": 16, "w": 12, "h": 8}
        started = self._start(source="grafana", grafana_json=json.dumps(grafana))
        answer = {
            "dashboard_name": "Orders",
            "panels": [
                {
                    "key": "p3",
                    "title": "Payments",
                    "outcome": "approximated",
                    "reason": "Uses orders_total because the project has no payments metric.",
                    "query": {"language": "promql", "promql": "sum(rate(orders_total))"},
                },
                {
                    "key": "p4",
                    "title": "Refunds",
                    "outcome": "imported",
                    "reason": "",
                    "query": {"language": "promql", "promql": "rate(refunds_total)"},
                },
            ],
        }

        with patch(f"{IMPORTER}.ph_scoped_capture") as scoped_capture:
            self._finish_run(started["id"], run_status=TaskRun.Status.COMPLETED, output=answer)
        capture = scoped_capture.return_value.__enter__.return_value
        capture.assert_called_once()
        assert capture.call_args.kwargs["event"] == "metrics dashboard import finished"
        assert capture.call_args.kwargs["distinct_id"] == str(self.user.distinct_id)
        assert capture.call_args.kwargs["properties"]["$update_person_last_seen_at"] is False

        first = self.client.get(f"{self.url}{started['id']}/").json()
        second = self.client.get(f"{self.url}{started['id']}/").json()

        assert first["status"] == "completed"
        assert first["summary"] == {"total": 4, "imported": 2, "approximated": 1, "failed": 1, "skipped": 0}
        assert [(panel["key"], panel["outcome"]) for panel in first["panels"]] == [
            ("p1", "imported"),
            ("p2", "imported"),
            ("p4", "failed"),
            ("p3", "approximated"),
        ]
        assert "refunds_total" in first["panels"][2]["reason"]
        assert second["dashboard_id"] == first["dashboard_id"]
        assert Dashboard.objects.filter(team=self.team).count() == 1
        assert Dashboard.objects.get(id=first["dashboard_id"]).description == ""
        tiles = DashboardTile.objects.filter(dashboard_id=first["dashboard_id"])
        assert tiles.count() == 3
        # The failed p4 sat beside p2, so p2 takes the whole row.
        assert tiles.get(insight__name="Panel 2").layouts["sm"] == {"x": 0, "y": 1, "w": 12, "h": 3}
        self.storage.delete.assert_called()

    def test_an_agent_panel_without_variable_references_says_so(self) -> None:
        templating = [{"name": "job", "type": "custom", "query": "api,web", "current": {"value": "api"}}]
        started = self._start(
            source="grafana", grafana_json=_grafana('rate(payments_total{job="$job"}[5m])', templating=templating)
        )
        answer = {
            "dashboard_name": "Orders",
            "panels": [
                {
                    "key": "p2",
                    "title": "Payments",
                    "outcome": "approximated",
                    "reason": "Uses orders_total.",
                    "query": {"language": "promql", "promql": 'sum(rate(orders_total{job="api"}))'},
                }
            ],
        }

        self._finish_run(started["id"], run_status=TaskRun.Status.COMPLETED, output=answer)
        body = self.client.get(f"{self.url}{started['id']}/").json()

        assert "keeps the saved values" in body["panels"][1]["reason"]

    @parameterized.expand(
        [
            ("run_failed", TaskRun.Status.FAILED, None, "stopped before it finished"),
            ("unreadable_answer", TaskRun.Status.COMPLETED, {"panels": "none"}, "cannot read"),
        ]
    )
    def test_a_failed_agent_run_creates_no_dashboard(
        self, _name: str, run_status: str, output: dict[str, Any] | None, error: str
    ) -> None:
        grafana_json = _grafana("rate(payments_total[5m])")
        started = self._start(source="grafana", grafana_json=grafana_json)

        self._finish_run(started["id"], run_status=run_status, output=output)
        body = self.client.get(f"{self.url}{started['id']}/").json()

        assert (body["status"], body["dashboard_id"]) == ("failed", None)
        assert error in body["error"]
        assert not Dashboard.objects.filter(team=self.team).exists()
        retry = self.client.get(f"{self.url}{started['id']}/input/").json()
        assert (retry["source"], retry["name"], retry["grafana_json"]) == ("grafana", None, grafana_json)

    def test_a_dismissed_import_leaves_the_list_and_its_input(self) -> None:
        started = self._start(source="grafana", grafana_json=_grafana("rate(payments_total[5m])"))
        dismiss_url = f"{self.url}{started['id']}/dismiss/"

        assert self.client.post(dismiss_url).status_code == status.HTTP_409_CONFLICT

        self._finish_run(started["id"], run_status=TaskRun.Status.FAILED, output=None)
        self.storage.delete.side_effect = OSError("storage unavailable")
        assert self.client.post(dismiss_url).status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert [item["id"] for item in self.client.get(self.url).json()] == [started["id"]]

        self.storage.delete.side_effect = lambda path: self.stored.pop(path, None)
        assert self.client.post(dismiss_url).status_code == status.HTTP_204_NO_CONTENT

        assert self.client.get(self.url).json() == []
        assert self.client.get(f"{self.url}{started['id']}/input/").status_code == status.HTTP_404_NOT_FOUND
        assert self.stored == {}

    def test_screenshot_import_places_the_panels_that_the_agent_read(self) -> None:
        started = self._start(source="screenshot", image_base64=_png())
        run = TaskRun.objects.get(task_id=started["id"])
        assert {artifact["name"] for artifact in run.artifacts} == {"brief.json", "screenshot.png"}

        self._finish_run(
            started["id"],
            run_status=TaskRun.Status.COMPLETED,
            output={
                "dashboard_name": "Checkout",
                "panels": [
                    {
                        "key": "s1",
                        "title": "Latency",
                        "outcome": "imported",
                        "reason": "",
                        "query": {"language": "histogram", "histogram_metric": "checkout.duration"},
                        "display": {"type": "heatmap", "unit": "s"},
                        "layout": {"x": 0, "y": 0, "w": 8, "h": 4},
                    },
                    {
                        "key": "s2",
                        "title": "Orders",
                        "outcome": "imported",
                        "reason": "",
                        "query": {"language": "promql", "promql": "sum(rate(orders_total))"},
                        "display": {"type": "stat", "unit": "short"},
                        "layout": {"x": 6, "y": 0, "w": 6, "h": 2},
                    },
                ],
            },
        )
        body = self.client.get(f"{self.url}{started['id']}/").json()

        assert body["status"] == "completed", body
        tiles = {
            tile.insight.name: (tile.insight.query, tile.layouts["sm"])
            for tile in DashboardTile.objects.filter(dashboard_id=body["dashboard_id"])
            if tile.insight is not None
        }
        assert tiles["Latency"] == (
            {
                "kind": "MetricsHistogramQuery",
                "metricName": "checkout.duration",
                "metricType": "histogram",
                "unit": "s",
            },
            {"x": 0, "y": 0, "w": 7, "h": 4},
        )
        # The agent overlapped the two boxes of one row, so they share the row.
        assert tiles["Orders"][1] == {"x": 7, "y": 0, "w": 5, "h": 2}
        assert "short" not in json.dumps(tiles["Orders"][0])
        assert Dashboard.objects.get(id=body["dashboard_id"]).name == "Checkout"

    @parameterized.expand([("layout_matches", True), ("same_answer_again", False)])
    @override_settings(BROWSERLESS_CDP_URL="ws://browserless.test")
    def test_screenshot_import_moves_the_tiles_until_a_picture_matches_the_screenshot(
        self, _name: str, says_it_matches: bool
    ) -> None:
        started = self._start(source="screenshot", image_base64=_png())
        assert TaskRun.objects.get(task_id=started["id"]).state["caller_ends_run"] is True

        def panel(key: str, layout: dict[str, int]) -> dict[str, Any]:
            return {
                "key": key,
                "title": key,
                "outcome": "imported",
                "reason": "",
                "query": {"language": "promql", "promql": "sum(rate(orders_total))"},
                "display": {"type": "line"},
                "layout": layout,
            }

        saved_at: list[datetime] = []

        def answer(output: dict[str, Any]) -> dict[str, Any]:
            run = TaskRun.objects.get(task_id=started["id"])
            run.output = output
            with (
                patch(
                    "products.metrics.backend.tasks.tasks.check_metrics_dashboard_import_layout.delay",
                    side_effect=lambda team_id, task_id, saved: check_dashboard_import_layout(
                        team_id=team_id, import_id=task_id, saved_at=datetime.fromisoformat(saved)
                    ),
                ),
                self.captureOnCommitCallbacks(execute=True),
            ):
                run.save(update_fields=["output", "updated_at"])
            saved_at.append(run.updated_at)
            return self.client.get(f"{self.url}{started['id']}/").json()

        def layouts(dashboard_id: int) -> dict[str, dict[str, int]]:
            return {
                str(tile.insight.name): tile.layouts["sm"]
                for tile in DashboardTile.objects.filter(dashboard_id=dashboard_id)
                if tile.insight is not None
            }

        first = {
            "dashboard_name": "Checkout",
            "panels": [panel("s1", {"x": 0, "y": 0, "w": 12, "h": 4}), panel("s2", {"x": 0, "y": 4, "w": 12, "h": 4})],
        }
        with (
            patch(f"{IMPORTER}.render_png_export", return_value=(None, b"picture")) as render,
            patch(f"{IMPORTER}.tasks_facade.upload_task_run_artifacts", return_value=([], [])),
            patch(f"{IMPORTER}.tasks_facade.signal_task_run_user_message", return_value=True) as send,
            patch(f"{IMPORTER}.tasks_facade.signal_workflow_completion") as complete,
        ):
            checking = answer(first)
            # A second delivery of the first save is no reply to the picture, so the check keeps waiting.
            check_dashboard_import_layout(team_id=self.team.id, import_id=started["id"], saved_at=saved_at[0])
            redelivered = self.client.get(f"{self.url}{started['id']}/").json()
            dashboard_id = checking["dashboard_id"]
            side_by_side = {
                **first,
                "panels": [
                    panel("s1", {"x": 0, "y": 0, "w": 6, "h": 4}),
                    panel("s2", {"x": 6, "y": 0, "w": 6, "h": 4}),
                ],
            }
            moved = answer(side_by_side)
            matched = answer({**side_by_side, "layout_matches": True} if says_it_matches else side_by_side)

        assert (checking["status"], checking["phase"], checking["layout_round"]) == ("running", "checking_layout", 1)
        assert (redelivered["status"], redelivered["layout_round"]) == ("running", 1)
        assert render.call_args.kwargs["dashboard_id"] == dashboard_id
        assert (moved["status"], moved["layout_round"]) == ("running", 2)
        assert "check 2 of 3" in send.call_args.kwargs["content"]
        assert matched["status"] == "completed"
        complete.assert_called_once()
        assert Dashboard.objects.filter(team=self.team).count() == 1
        assert layouts(dashboard_id) == {"s1": {"x": 0, "y": 0, "w": 6, "h": 4}, "s2": {"x": 6, "y": 0, "w": 6, "h": 4}}

    @override_settings(BROWSERLESS_CDP_URL="ws://browserless.test")
    def test_a_layout_check_run_that_times_out_still_builds_its_answer(self) -> None:
        started = self._start(source="screenshot", image_base64=_png())
        answer = {
            "dashboard_name": "Checkout",
            "panels": [
                {
                    "key": "s1",
                    "title": "Orders",
                    "outcome": "imported",
                    "reason": "",
                    "query": {"language": "promql", "promql": "sum(rate(orders_total))"},
                    "display": {"type": "line"},
                    "layout": {"x": 0, "y": 0, "w": 12, "h": 4},
                }
            ],
        }

        self._finish_run(started["id"], run_status=TaskRun.Status.FAILED, output=answer)
        body = self.client.get(f"{self.url}{started['id']}/").json()

        assert (body["status"], body["summary"]["imported"]) == ("completed", 1)
        assert Dashboard.objects.filter(id=body["dashboard_id"], team=self.team).exists()

    @parameterized.expand(
        [
            (
                "import_flag_off",
                {"source": "grafana", "grafana_json": _grafana("up")},
                status.HTTP_403_FORBIDDEN,
                "flag",
            ),
            (
                "ai_processing_off",
                {"source": "grafana", "grafana_json": _grafana("up")},
                status.HTTP_403_FORBIDDEN,
                "ai",
            ),
            ("not_json", {"source": "grafana", "grafana_json": "{panels"}, status.HTTP_400_BAD_REQUEST, None),
            (
                "nested_too_deeply",
                {"source": "grafana", "grafana_json": "[" * 100_000},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "unreadable_number",
                {"source": "grafana", "grafana_json": '{"panels": [{"type": "text", "gridPos": {"w": 1e999}}]}'},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            ("not_an_image", {"source": "screenshot", "image_base64": "aGVsbG8="}, status.HTTP_400_BAD_REQUEST, None),
        ]
    )
    def test_refuses_imports_it_cannot_run(
        self, _name: str, body: dict[str, Any], expected_status: int, switch: str | None
    ) -> None:
        if switch == "flag":
            self.flags.discard("metrics-dashboard-import")
        if switch == "ai":
            self.organization.is_ai_data_processing_approved = False
            self.organization.save(update_fields=["is_ai_data_processing_approved"])

        response = self.client.post(self.url, body, format="json")

        assert response.status_code == expected_status, response.json()
        assert not Dashboard.objects.filter(team=self.team).exists()
        assert not Task.objects.filter(team=self.team).exists()

    def test_three_running_imports_per_user(self) -> None:
        for _ in range(3):
            self._start(source="grafana", grafana_json=_grafana("rate(payments_total[5m])"))

        response = self.client.post(
            self.url, {"source": "grafana", "grafana_json": _grafana("rate(refunds_total[5m])")}, format="json"
        )

        assert response.status_code == status.HTTP_409_CONFLICT
        assert Task.objects.filter(team=self.team).count() == 3
        self.storage.delete.assert_called()

    @parameterized.expand(
        [
            ("free_plan_at_the_limit", [], 1, "rate(payments_total[5m])", status.HTTP_429_TOO_MANY_REQUESTS),
            ("earlier_imports_left_the_window", [], 25, "rate(payments_total[5m])", status.HTTP_201_CREATED),
            (
                "teams_or_enterprise_plan",
                [{"key": "sso_enforcement", "name": "SSO enforcement"}],
                1,
                "rate(payments_total[5m])",
                status.HTTP_201_CREATED,
            ),
            ("import_without_an_agent", [], 1, "sum(rate(orders_total[5m]))", status.HTTP_201_CREATED),
        ]
    )
    def test_five_free_agent_imports_per_project_each_day(
        self, _name: str, features: list[dict[str, str]], hours_ago: int, expr: str, expected_status: int
    ) -> None:
        self.organization.available_product_features = features
        self.organization.save(update_fields=["available_product_features"])
        other = User.objects.create_and_join(self.organization, "other@example.com", "password")
        for index in range(5):
            Task.objects.create(
                team=self.team,
                created_by=other,
                title=f"Import {index}",
                origin_product=Task.OriginProduct.METRICS_IMPORT,
                created_at=timezone.now() - timedelta(hours=hours_ago),
            )

        response = self.client.post(self.url, {"source": "grafana", "grafana_json": _grafana(expr)}, format="json")

        assert response.status_code == expected_status, response.json()
        started = 1 if expected_status == status.HTTP_201_CREATED and response.json()["id"] else 0
        assert Task.objects.filter(team=self.team).count() == 5 + started

    def test_one_list_request_finalizes_at_most_one_ended_import(self) -> None:
        answer = {
            "dashboard_name": "Orders",
            "panels": [
                {
                    "key": "p3",
                    "title": "Payments",
                    "outcome": "approximated",
                    "reason": "Uses orders_total.",
                    "query": {"language": "promql", "promql": "sum(rate(orders_total))"},
                }
            ],
        }
        started = [
            self._start(
                source="grafana", grafana_json=_grafana("sum(rate(orders_total[5m]))", "rate(payments_total[5m])")
            )
            for _ in range(2)
        ]
        # The runs end without the task run receiver, as when the background finalizer is down.
        for item in started:
            TaskRun.objects.filter(task_id=item["id"]).update(status=TaskRun.Status.COMPLETED, output=answer)

        first = self.client.get(self.url).json()
        second = self.client.get(self.url).json()

        assert sorted(item["status"] for item in first) == ["completed", "running"]
        assert [item["status"] for item in second] == ["completed", "completed"]
        assert Dashboard.objects.filter(team=self.team).count() == 2

    def test_an_import_that_another_worker_holds_does_not_block_the_next_one(self) -> None:
        answer = {
            "dashboard_name": "Orders",
            "panels": [
                {
                    "key": "p3",
                    "title": "Payments",
                    "outcome": "approximated",
                    "reason": "Uses orders_total.",
                    "query": {"language": "promql", "promql": "sum(rate(orders_total))"},
                }
            ],
        }
        # The list is newest first, so the held import starts last and comes first.
        free, held = (
            self._start(
                source="grafana", grafana_json=_grafana("sum(rate(orders_total[5m]))", "rate(payments_total[5m])")
            )
            for _ in range(2)
        )
        for item in (held, free):
            TaskRun.objects.filter(task_id=item["id"]).update(status=TaskRun.Status.COMPLETED, output=answer)
        task = Task.objects.get(id=held["id"])
        assert task.state is not None
        task.state[IMPORT_STATE_KEY]["finalizing_since"] = timezone.now().isoformat()
        task.save(update_fields=["state"])

        statuses = {item["id"]: item["status"] for item in self.client.get(self.url).json()}

        assert statuses == {held["id"]: "running", free["id"]: "completed"}

    def test_agent_checks_show_as_panel_progress(self) -> None:
        started = self._start(
            source="grafana", grafana_json=_grafana("sum(rate(orders_total[5m]))", "rate(payments_total[5m])")
        )
        run = TaskRun.objects.get(task_id=started["id"])
        assert f'set import_id to "{run.id}"' in run.state["pending_user_message"]

        def progress() -> list[tuple[str, str]]:
            body = self.client.get(f"{self.url}{started['id']}/").json()
            return [(panel["title"], panel["state"]) for panel in body["panel_progress"]]

        def check(query: str) -> None:
            panel = {"key": "p3", "title": "Payments", "language": "promql", "promql": query}
            response = self.client.post(
                f"{self.url}validate/", {"panels": [panel], "import_id": str(run.id)}, format="json"
            )
            assert response.status_code == status.HTTP_200_OK

        assert progress() == [("Panel 2", "done"), ("Panel 3", "waiting")]
        check("rate(payments_total)")
        assert progress() == [("Panel 2", "done"), ("Panel 3", "working")]
        check("sum(rate(orders_total))")
        assert progress() == [("Panel 2", "done"), ("Panel 3", "done")]

    def test_a_matching_import_shows_the_agent_action(self) -> None:
        started = self._start(source="grafana", grafana_json=_grafana("rate(payments_total[5m])"))
        run = TaskRun.objects.get(task_id=started["id"])
        run.status = TaskRun.Status.IN_PROGRESS
        run.save(update_fields=["status"])
        now = timezone.now()
        update = {
            "sessionUpdate": "tool_call",
            "toolCallId": "call-1",
            "_meta": {"claudeCode": {"toolName": "mcp__posthog__exec"}},
            "rawInput": {"command": 'call metric-names-list {"value": "payments"}'},
        }
        run.append_log(
            [
                {
                    "type": "notification",
                    "timestamp": (now - timedelta(seconds=30)).isoformat(),
                    "notification": {"method": "session/update", "params": {"update": update}},
                }
            ]
        )

        with time_machine.travel(now, tick=False):
            body = self.client.get(f"{self.url}{started['id']}/").json()

        assert body["phase"] == "matching"
        assert body["agent_activity"] == {
            "kind": "searching_metrics",
            "seconds": 30,
            "idle_seconds": 30,
            "subject": "payments",
            "panel_count": None,
        }

    def test_validate_reports_what_to_fix_for_each_panel(self) -> None:
        response = self.client.post(
            f"{self.url}validate/",
            {
                "panels": [
                    {"key": "ok", "language": "promql", "promql": "sum(rate(orders_total))"},
                    {"key": "unknown", "language": "promql", "promql": "rate(payments_total)"},
                    {"key": "sql", "language": "hogql", "hogql": "SELECT count() FROM logs"},
                    {
                        "key": "histogram",
                        "language": "builder",
                        "builder": {
                            "clauses": [
                                {"name": "a", "metric_name": "orders_total", "aggregation": "histogram_quantile"}
                            ]
                        },
                    },
                    {
                        "key": "p95",
                        "language": "builder",
                        "builder": {"clauses": [{"name": "a", "metric_name": "orders_total", "aggregation": "p95"}]},
                    },
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        results = {item["key"]: item for item in response.json()["results"]}
        assert results["ok"]["valid"] is True
        assert "payments_total" in results["unknown"]["error"]
        assert "{filters}" in results["sql"]["error"]
        assert "quantile" in results["histogram"]["error"]
        assert results["p95"]["valid"] is True

    def test_another_users_import_is_not_visible(self) -> None:
        own = self._start(source="grafana", grafana_json=_grafana("rate(payments_total[5m])"))
        started = self._start(source="grafana", grafana_json=_grafana("rate(refunds_total[5m])"))
        other = User.objects.create_and_join(self.organization, "other@example.com", "password")
        Task.objects.filter(id=started["id"]).update(created_by=other)

        response = self.client.get(f"{self.url}{started['id']}/")
        listed = self.client.get(self.url).json()

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert [(item["id"], item["status"], item["phase"]) for item in listed] == [(own["id"], "running", "starting")]


class TestImageForRetry(SimpleTestCase):
    def test_a_screenshot_too_large_as_png_comes_back_within_the_upload_limit(self) -> None:
        buffer = io.BytesIO()
        Image.frombytes("RGB", (1568, 1568), os.urandom(1568 * 1568 * 3)).save(buffer, format="PNG")
        assert len(buffer.getvalue()) > MAX_IMAGE_BYTES

        content, content_type = _image_for_retry(buffer.getvalue())

        assert (content_type, len(content) <= MAX_IMAGE_BYTES) == ("image/jpeg", True)
