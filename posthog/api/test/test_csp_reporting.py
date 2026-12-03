from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache

from rest_framework import status

from posthog.api.csp_reporting import MAX_PROPERTIES_BYTES
from posthog.rate_limit import AIBurstRateThrottle


@patch("posthog.api.csp_reporting.build_openai_client")
class TestCSPReportingExplain(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.url = f"/api/projects/{self.team.pk}/csp-reporting/explain/"

    def _post(self, properties: dict):
        return self.client.post(self.url, {"properties": properties}, format="json")

    def test_rejects_oversized_properties_without_calling_the_model(self, build_client: MagicMock) -> None:
        response = self._post({"original_policy": "x" * MAX_PROPERTIES_BYTES})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        build_client.assert_not_called()

    def test_session_requests_are_throttled(self, build_client: MagicMock) -> None:
        build_client.return_value.chat.completions.create.return_value.choices = [
            MagicMock(message=MagicMock(content="explanation"))
        ]

        with patch.object(AIBurstRateThrottle, "rate", "2/minute"):
            assert self._post({"violated_directive": "script-src"}).status_code == status.HTTP_200_OK
            assert self._post({"violated_directive": "script-src"}).status_code == status.HTTP_200_OK
            throttled = self._post({"violated_directive": "script-src"})

        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert build_client.call_count == 2
