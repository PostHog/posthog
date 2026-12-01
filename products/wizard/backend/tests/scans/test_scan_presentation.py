import json

from posthog.test.base import APIBaseTest

from drf_spectacular.generators import EndpointEnumerator
from parameterized import parameterized
from rest_framework import status

from products.wizard.backend.models import WizardDetectedTool, WizardScan

DISCOVERY = {
    "repo_type": "monorepo",
    "workspace_tool": "pnpm",
    "complete": True,
    "project_count": 2,
    "projects": [
        {
            "path": "apps/web",
            "traits": {"framework": "nextjs"},
            "sources": {"framework": [{"source": "static", "value": "nextjs"}]},
            "unsettled": [],
        }
    ],
    "selection": None,
}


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

    def test_requires_wizard_session_write_scope(self) -> None:
        token = self.create_personal_api_key_with_scopes(["wizard_session:read"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        assert self._post() == status.HTTP_403_FORBIDDEN

    def test_lists_detected_sources(self) -> None:
        payload = {**self._payload(), "tools": [{"kind": "Stripe", "signals": [{"source": "npm", "name": "stripe"}]}]}
        self.client.post(f"/api/projects/{self.team.id}/wizard/scans/", payload, format="json")

        response = self.client.get(f"/api/projects/{self.team.id}/wizard/scans/detected_sources/")

        assert response.status_code == status.HTTP_200_OK
        assert [source["warehouse_source_type"] for source in response.json()] == ["Stripe"]

    @parameterized.expand([("discovery",), ("scans",)])
    def test_both_report_routes_store_the_projects_and_each_tools_project(self, route: str) -> None:
        payload = {
            **self._payload(),
            "discovery": DISCOVERY,
            "tools": [
                {"kind": "Stripe", "project": "apps/web", "signals": [{"source": "npm", "name": "stripe"}]},
                {"kind": "Stripe", "project": "apps/api", "signals": [{"source": "npm", "name": "stripe"}]},
                {"kind": "Amplitude", "signals": [{"source": "npm", "name": "@amplitude/analytics-browser"}]},
            ],
        }
        url = f"/api/projects/{self.team.id}/wizard/{route}/"

        first = self.client.post(url, payload, format="json")
        replay = self.client.post(url, payload, format="json")
        sources = self.client.get(f"{url}detected_sources/")

        assert first.status_code == status.HTTP_201_CREATED
        assert replay.status_code == status.HTTP_200_OK
        assert sources.status_code == status.HTTP_200_OK
        assert {source["kind"] for source in sources.json()} == {"Stripe", "Amplitude"}
        scan = WizardScan.objects.for_team(self.team.id).get(id=first.json()["id"])
        assert scan.discovery is not None
        assert scan.discovery["projects"][0]["path"] == "apps/web"
        assert scan.discovery["projects"][0]["sources"]["framework"] == [{"source": "static", "value": "nextjs"}]
        projects = {tool.kind: tool.projects for tool in WizardDetectedTool.objects.for_team(self.team.id)}
        assert projects == {"Stripe": ["apps/api", "apps/web"], "Amplitude": []}

    @parameterized.expand(
        [
            ("a_count_past_the_cap", {"project_count": 2**64}),
            ("half_a_surrogate_pair", {"workspace_tool": "\ud800"}),
            ("a_null_character", {"workspace_tool": "pn\u0000pm"}),
            ("more_than_64_kb", {"workspace_tool": "p" * (64 * 1024)}),
        ]
    )
    def test_refuses_discovery_data_the_database_cannot_keep(self, _name: str, over: dict[str, object]) -> None:
        payload = {**self._payload(), "discovery": {**DISCOVERY, **over}}

        # Sent as JSON text: a client cannot encode half a surrogate pair, but an escape names one.
        response = self.client.post(
            f"/api/projects/{self.team.id}/wizard/discovery/",
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not WizardScan.objects.for_team(self.team.id).exists()

    def test_only_the_discovery_route_is_documented(self) -> None:
        documented = {
            path
            for path, *_ in EndpointEnumerator().get_api_endpoints()
            if "/wizard/discovery/" in path or "/wizard/scans/" in path
        }

        assert documented == {
            "/api/projects/{project_id}/wizard/discovery/",
            "/api/projects/{project_id}/wizard/discovery/detected_sources/",
        }
