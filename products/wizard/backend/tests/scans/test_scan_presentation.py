from posthog.test.base import APIBaseTest

from parameterized import parameterized
from rest_framework import status


class TestWizardScanViewSet(APIBaseTest):
    def _payload(self) -> dict:
        return {
            "session_id": "onboarding-nextjs-2026-05-19T10:00:00Z",
            "program": "posthog-integration",
            "wizard_version": "2.0.0",
            "workspace_fingerprint": "a" * 64,
            "scanned_at": "2026-05-19T10:00:00Z",
            "tools": [{"kind": "Amplitude", "signals": [{"source": "npm", "name": "@amplitude/analytics-browser"}]}],
        }

    def _post(self) -> int:
        return self.client.post(
            f"/api/projects/{self.team.id}/wizard/scans/", self._payload(), format="json"
        ).status_code

    def test_records_a_scan_once_per_session(self) -> None:
        assert self._post() == status.HTTP_201_CREATED
        assert self._post() == status.HTTP_200_OK

    @parameterized.expand(
        [
            (["wizard_session:write"], status.HTTP_201_CREATED),
            (["external_data_source:write"], status.HTTP_201_CREATED),
            (["wizard_session:read", "external_data_source:read"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_scan_scopes(self, scopes: list[str], expected_status: int) -> None:
        token = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        assert self._post() == expected_status

    def test_warehouse_scope_does_not_list_detected_sources(self) -> None:
        token = self.create_personal_api_key_with_scopes(["external_data_source:write"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.client.get(f"/api/projects/{self.team.id}/wizard/scans/detected_sources/")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_lists_detected_sources(self) -> None:
        payload = {**self._payload(), "tools": [{"kind": "Stripe", "signals": [{"source": "npm", "name": "stripe"}]}]}
        self.client.post(f"/api/projects/{self.team.id}/wizard/scans/", payload, format="json")

        response = self.client.get(f"/api/projects/{self.team.id}/wizard/scans/detected_sources/")

        assert response.status_code == status.HTTP_200_OK
        assert [source["warehouse_source_type"] for source in response.json()] == ["Stripe"]
