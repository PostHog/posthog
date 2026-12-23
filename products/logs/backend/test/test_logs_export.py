import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.schema import LogsQuery

from products.exports.backend.models.exported_asset import ExportedAsset
from products.logs.backend.logs_query_runner import MAX_CUSTOM_COLUMNS
from products.logs.backend.presentation.views.api import LogsExportRequestSerializer, build_export_context


def _minimal_query_data() -> dict:
    return {
        "dateRange": {"date_from": "2024-01-01T00:00:00Z", "date_to": "2024-01-02T00:00:00Z"},
        "filterGroup": {"type": "AND", "values": []},
        "severityLevels": [],
        "serviceNames": [],
    }


@parameterized.expand(
    [
        ("boolean", False),
        ("object", {}),
        ("string", ""),
        ("invalid item", [42]),
        ("missing label", [{"expression": "body"}]),
        ("blank expression", [{"label": "Service", "expression": " "}]),
    ]
)
def test_rejects_invalid_export_columns(_case: str, columns: object) -> None:
    serializer = LogsExportRequestSerializer(data={"query": _minimal_query_data(), "columns": columns})
    assert not serializer.is_valid()
    assert "columns" in serializer.errors


@pytest.mark.parametrize("custom_columns", ["body", ["   "], [42]])
def test_rejects_invalid_custom_columns(custom_columns: object) -> None:
    with pytest.raises(ValidationError, match="customColumns"):
        build_export_context({"customColumns": custom_columns}, [])


def test_export_limit_counts_distinct_expressions_across_query_and_columns() -> None:
    expressions = [f"attributes.key{i}" for i in range(MAX_CUSTOM_COLUMNS)]
    query: dict[str, object] = {"customColumns": expressions}
    context = build_export_context(query, [{"label": "Duplicate", "expression": expressions[0]}])
    source = context["source"]
    assert isinstance(source, dict)
    assert source["customColumns"] == expressions

    with pytest.raises(ValidationError, match="Too many custom columns"):
        build_export_context(query, [{"label": "Extra", "expression": "body"}])


def test_export_preserves_flat_filters() -> None:
    filters = [{"key": "message", "type": "log", "operator": "icontains", "value": "connection"}]
    source = build_export_context({"filterGroup": filters}, [])["source"]
    assert isinstance(source, dict)
    assert source["filterGroup"] == {"type": "AND", "values": [{"type": "AND", "values": filters}]}


class TestLogsExportEndpoint(APIBaseTest):
    @patch("products.logs.backend.presentation.views.api.report_user_action")
    @patch("products.logs.backend.presentation.views.api.export_asset")
    def test_export_creates_asset_with_correct_context(
        self, mock_export_asset: MagicMock, mock_report: MagicMock
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/logs/export/",
            data={
                "query": _minimal_query_data(),
                "columns": ["timestamp", "body"],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["export_format"] == "text/csv"

        asset = ExportedAsset.objects.get(id=response.json()["id"])
        assert asset.export_context is not None
        assert asset.export_context["source"]["kind"] == "LogsQuery"
        assert asset.export_context["columns"] == ["timestamp", "body"]
        mock_export_asset.delay.assert_called_once_with(asset.id)

        mock_report.assert_called_once()
        assert mock_report.call_args[0][1] == "logs export requested"
        assert mock_report.call_args[0][2]["columns_count"] == 2

    @parameterized.expand(
        [
            (
                ["my-service"],
                {"date_from": "2024-01-01T00:00:00Z", "date_to": "2024-01-07T00:00:00Z"},
                "logs-my-service-2024-01-01-to-2024-01-07",
            ),
            (
                ["service-a", "service-b", "service-c"],
                {"date_from": "2024-01-01T00:00:00Z", "date_to": "2024-01-07T00:00:00Z"},
                "logs-3-services-2024-01-01-to-2024-01-07",
            ),
            (
                [],
                {"date_from": "2024-01-01T00:00:00Z", "date_to": "2024-01-07T00:00:00Z"},
                "logs-all-services-2024-01-01-to-2024-01-07",
            ),
            (
                ["my-service"],
                {"date_from": "2024-01-01T00:00:00Z"},
                "logs-my-service-from-2024-01-01",
            ),
        ]
    )
    @patch("products.logs.backend.presentation.views.api.export_asset")
    def test_export_filename_includes_service_and_date_range(
        self, service_names: list[str], date_range: dict[str, str], expected_filename: str, mock_export_asset: MagicMock
    ) -> None:
        query_data = _minimal_query_data()
        query_data["serviceNames"] = service_names
        query_data["dateRange"] = date_range

        response = self.client.post(
            f"/api/projects/{self.team.pk}/logs/export/",
            data={"query": query_data},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

        asset = ExportedAsset.objects.get(id=response.json()["id"])
        assert asset.export_context is not None
        assert asset.export_context["filename"] == expected_filename

    @parameterized.expand([("omitted", {}), ("null", {"columns": None})])
    @patch("products.logs.backend.presentation.views.api.export_asset")
    def test_export_without_columns(self, _case: str, data: dict[str, object], mock_export_asset: MagicMock) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/logs/export/",
            data={"query": _minimal_query_data(), **data},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        asset = ExportedAsset.objects.get(id=response.json()["id"])
        assert asset.export_context is not None
        assert asset.export_context["columns"] == []

    @parameterized.expand([({},), ({"filterGroup": []},)])
    @patch("products.logs.backend.presentation.views.api.export_asset")
    def test_export_normalizes_query_defaults(self, query: dict, mock_export_asset: MagicMock) -> None:
        response = self.client.post(f"/api/projects/{self.team.pk}/logs/export/", {"query": query}, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        asset = ExportedAsset.objects.get(id=response.json()["id"])
        assert asset.export_context is not None
        source = LogsQuery.model_validate(asset.export_context["source"])
        assert source.dateRange.date_from == "-1h"
        assert source.filterGroup.values == []
        assert source.severityLevels == []
        assert source.serviceNames == []

    @patch("products.logs.backend.presentation.views.api.export_asset")
    def test_export_rejects_invalid_query_before_enqueue(self, mock_export_asset: MagicMock) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/logs/export/", {"query": {"filterGroup": "bad"}}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_export_asset.delay.assert_not_called()
        assert not ExportedAsset.objects.filter(team=self.team).exists()

    def test_export_rejects_missing_query(self):
        response = self.client.post(
            f"/api/projects/{self.team.pk}/logs/export/",
            data={"format": "csv"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_export_rejects_non_object_query(self):
        # A non-object `query` (e.g. a bare string) used to crash with an unhandled
        # AttributeError on the first `.get()` call instead of a clean 400.
        response = self.client.post(
            f"/api/projects/{self.team.pk}/logs/export/",
            data={"query": "not-an-object"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
