from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from rest_framework import status

from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.session_replay.backend.models.session_recording import SessionRecording


class TestSessionRecordingExternalReferences(APIBaseTest):
    def _github_integration(self, team: Team) -> IntegrationRecord:
        return IntegrationManager.github.oauth.create(
            team.pk, external_id=f"gh-{team.pk}", config={"account": {"name": "acme"}}
        )

    @patch("products.session_replay.backend.models.session_recording.SessionRecording.load_metadata", return_value=True)
    @patch.object(GitHubIntegration, "api_request")
    def test_creating_a_github_issue_links_it_to_the_recording(self, api_request: MagicMock, _load_metadata) -> None:
        api_request.return_value = MagicMock(status_code=201, json=lambda: {"number": 12})
        integration = self._github_integration(self.team)

        response = self.client.post(
            f"/api/projects/{self.team.id}/session_recording_external_references/",
            {
                "integration_id": integration.id,
                "session_recording_id": "session-1",
                "config": {"title": "Checkout breaks", "body": "Steps", "repository": "shop", "timestamp": 65},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        created = response.json()
        assert created["external_url"] == "https://github.com/acme/shop/issues/12"
        assert (created["title"], created["issue_id"], created["metadata"]) == (
            "Checkout breaks",
            "#12",
            {"repository": "shop"},
        )
        sent = api_request.call_args.kwargs["json_body"]
        assert sent["body"].endswith(f"/project/{self.team.id}/replay/session-1?t=1m5s")

        recording = self.client.get(f"/api/projects/{self.team.id}/session_recordings/session-1/")
        assert recording.json()["external_references"] == [created]

    def test_options_describes_the_create_body(self) -> None:
        response = self.client.options(f"/api/projects/{self.team.id}/session_recording_external_references/")

        assert response.status_code == status.HTTP_200_OK
        assert set(response.json()["actions"]["POST"]) == {"integration_id", "session_recording_id", "config"}

    def test_an_integration_of_another_team_is_refused(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        integration = self._github_integration(other_team)

        response = self.client.post(
            f"/api/projects/{self.team.id}/session_recording_external_references/",
            {"integration_id": integration.id, "session_recording_id": "session-1", "config": {"title": "x"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SessionRecording.objects.filter(team=self.team, session_id="session-1").exists()
