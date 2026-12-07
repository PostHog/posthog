from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from parameterized import parameterized
from rest_framework import status


class TestClusteringRunViewSet(APIBaseTest):
    @parameterized.expand(
        [
            ("no label", {}, "manual"),
            ("blank label", {"run_label": ""}, "manual"),
            ("own label", {"run_label": "experiment-1"}, "experiment-1"),
        ]
    )
    def test_a_manual_run_always_carries_a_label(self, _name: str, body: dict, expected_label: str) -> None:
        temporal = MagicMock(start_workflow=AsyncMock())
        with (
            patch(
                "products.ai_observability.backend.api.clustering.posthoganalytics.feature_enabled", return_value=True
            ),
            patch("products.ai_observability.backend.api.clustering.sync_connect", return_value=temporal),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/llm_analytics/clustering_runs/", body, format="json"
            )

        assert response.status_code == status.HTTP_202_ACCEPTED, response.json()
        assert temporal.start_workflow.call_args.args[1].run_label == expected_label
