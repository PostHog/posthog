import os
import csv
import json

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from posthog.schema import DateRange, LogsQuery

from posthog.hogql.errors import QueryError

from posthog.clickhouse.client import sync_execute
from posthog.tasks.exporter import export_asset

from products.logs.backend.column_expressions import canonical_key
from products.logs.backend.logs_query_runner import MAX_CUSTOM_COLUMNS, LogsQueryRunner

# The shipped fixture log is timestamped 2025-12-16, service_name "argo-rollouts",
# severity "info", with resource_attributes["k8s.container.name"] = "argo-rollouts-dashboard".
DATE_FROM = "2025-12-16T00:00:00Z"
DATE_TO = "2025-12-17T00:00:00Z"


class TestLogsCustomColumns(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        sync_execute("TRUNCATE TABLE IF EXISTS logs32")
        with open(os.path.join(os.path.dirname(__file__), "test_logs.jsonnd")) as f:
            log_item = json.loads(f.readline())
            log_item["team_id"] = cls.team.id
            log_item["attributes_map_str"].update({"request_id__str": "req-123", "cached__str": "false"})
            sync_execute(f"INSERT INTO logs FORMAT JSONEachRow {json.dumps(log_item)}")

    @classmethod
    def tearDownClass(cls):
        sync_execute("TRUNCATE TABLE IF EXISTS logs32")
        super().tearDownClass()

    def _run(self, custom_columns: list[str]):
        query = LogsQuery(
            dateRange=DateRange(date_from=DATE_FROM, date_to=DATE_TO),
            serviceNames=["argo-rollouts"],
            severityLevels=[],
            filterGroup={"type": "AND", "values": []},
            customColumns=custom_columns,
        )
        return LogsQueryRunner(query, self.team).run()

    def test_custom_columns_resolve_and_align_to_aliases(self):
        # A shorthand map lookup and a HogQL transform, appended after the fixed columns.
        # Exact expected values fail if the positional result mapping (result[_FIXED_COLUMN_COUNT:])
        # drifts off the fixed column count, or if either resolution tier breaks.
        shorthand = "resource_attributes.k8s.container.name"
        expression = "upper(service_name)"
        # `pattern` backs the built-in Pattern column, which rides this same wire mechanism.
        response = self._run([shorthand, expression, "pattern"])

        self.assertEqual(
            response.columns, [canonical_key(shorthand), canonical_key(expression), canonical_key("pattern")]
        )
        self.assertEqual(len(response.results), 1)
        row = response.results[0]
        self.assertEqual(row[canonical_key(shorthand)], "argo-rollouts-dashboard")
        self.assertEqual(row[canonical_key(expression)], "ARGO-ROLLOUTS")
        # Empty rather than absent: the fixture predates pattern mining, but the field must resolve.
        self.assertEqual(row[canonical_key("pattern")], "")

    def test_export_includes_viewer_attributes_and_computed_columns(self) -> None:
        # Match attributeLookupExpression in the viewer's Configure columns menu.
        def attribute_column(key: str) -> dict[str, str]:
            return {
                "label": key,
                "expression": f"if(mapContains(attributes, '{key}'), attributes['{key}'], resource_attributes['{key}'])",
            }

        query = {
            "dateRange": {"date_from": DATE_FROM, "date_to": DATE_TO},
            "filterGroup": {"type": "AND", "values": []},
            "serviceNames": ["argo-rollouts"],
            "severityLevels": [],
        }
        hour = "toStartOfHour(timestamp)"
        viewer = self.client.post(
            f"/api/projects/{self.team.pk}/logs/query/", {"query": {**query, "customColumns": [hour]}}, format="json"
        )
        assert viewer.status_code == 200
        viewer_hour = viewer.json()["results"][0][canonical_key(hour)]
        assert viewer_hour.startswith("2025-12-16T09:00:00")

        columns = [
            attribute_column("request_id"),
            attribute_column("cached"),
            attribute_column("missing"),
            attribute_column("k8s.container.name"),
            "resource_attributes.k8s.container.name",
            canonical_key("upper(service_name)"),
            {"label": "Service", "expression": "upper(service_name)"},
            {"label": "severity_text", "expression": "upper(service_name)"},
            "severity_text",
            {"label": "=Tags", "expression": "['@web', 'test']"},
            {"label": "Duration", "expression": "0.000001"},
            {"label": "Hour", "expression": hour},
        ]
        with (
            patch("products.logs.backend.presentation.views.api.export_asset.delay"),
            self.settings(OBJECT_STORAGE_ENABLED=False),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.pk}/logs/export/", {"query": query, "columns": columns}, format="json"
            )
            assert response.status_code == 201
            asset_id = response.json()["id"]
            export_asset(asset_id)
            download = self.client.get(f"/api/projects/{self.team.pk}/exports/{asset_id}/content?download=true")

        assert download.status_code == 200
        assert list(csv.reader(download.content.decode().splitlines())) == [
            [
                "request_id",
                "cached",
                "missing",
                "k8s.container.name",
                "resource_attributes.k8s.container.name",
                canonical_key("upper(service_name)"),
                "Service",
                "severity_text",
                "severity_text",
                "'=Tags",
                "Duration",
                "Hour",
            ],
            [
                "req-123",
                "false",
                "",
                "argo-rollouts-dashboard",
                "argo-rollouts-dashboard",
                "ARGO-ROLLOUTS",
                "ARGO-ROLLOUTS",
                "ARGO-ROLLOUTS",
                "info",
                "'@web,test",
                "0.000001",
                viewer_hour,
            ],
        ]

    def test_no_custom_columns_leaves_columns_null(self):
        # The frontend keys off a null `columns` to decide there are no custom columns to render.
        response = self._run([])
        self.assertIsNone(response.columns)
        self.assertEqual(len(response.results), 1)

    def test_too_many_custom_columns_rejected_by_runner(self):
        # The cap is enforced in the runner so every LogsQuery entry point is bounded — including
        # the CSV export worker, which copies query_data straight into a LogsQuery without the
        # interactive endpoint's 400 check. Exceeding the cap must fail before the query runs.
        with self.assertRaises(QueryError):
            self._run(["service_name"] * (MAX_CUSTOM_COLUMNS + 1))
