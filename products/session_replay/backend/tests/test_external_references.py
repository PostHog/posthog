from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models.integration import GitHubIntegration
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User

from products.access_control.backend.models.access_control import AccessControl
from products.session_replay.backend.facade.testing import produce_replay_summary
from products.session_replay.backend.models.session_recording import SessionRecording
from products.session_replay.backend.models.session_recording_external_reference import (
    SessionRecordingExternalReference,
)


class TestSessionRecordingExternalReferences(ClickhouseTestMixin, APIBaseTest):
    def _github_integration(self, team: Team) -> IntegrationRecord:
        return IntegrationManager.github.oauth.create(
            team.pk, external_id=f"gh-{team.pk}", config={"account": {"name": "acme"}}
        )

    def _deny(self, user: User, resource: str, resource_id: str | None) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=user, organization=self.organization),
        )

    def _create(self, integration_id: int, session_id: str = "session-1", **config: object):
        return self.client.post(
            f"/api/projects/{self.team.id}/session_recording_external_references/",
            {"integration_id": integration_id, "session_recording_id": session_id, "config": {"title": "x", **config}},
            format="json",
        )

    @patch("products.session_replay.backend.models.session_recording.SessionRecording.load_metadata", return_value=True)
    @patch.object(GitHubIntegration, "api_request")
    def test_creating_a_github_issue_links_it_to_the_recording(self, api_request: MagicMock, _load_metadata) -> None:
        api_request.return_value = MagicMock(status_code=201, json=lambda: {"number": 12})
        integration = self._github_integration(self.team)
        produce_replay_summary(team_id=self.team.pk, session_id="session-1")

        response = self._create(integration.id, title="Checkout breaks", body="Steps", repository="shop", timestamp=65)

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

    @parameterized.expand(
        [
            ("integration_of_another_team", status.HTTP_400_BAD_REQUEST, {}),
            ("session_this_project_never_recorded", status.HTTP_404_NOT_FOUND, {}),
            ("session_whose_row_another_team_holds", status.HTTP_404_NOT_FOUND, {}),
            ("row_whose_recording_is_gone", status.HTTP_404_NOT_FOUND, {}),
            ("recording_the_member_is_denied", status.HTTP_403_FORBIDDEN, {}),
            ("recordings_the_member_is_denied_in_the_project", status.HTTP_403_FORBIDDEN, {}),
            ("integration_the_member_is_denied", status.HTTP_403_FORBIDDEN, {}),
            ("repository_of_another_owner", status.HTTP_400_BAD_REQUEST, {"repository": "other-org/shop"}),
            ("repository_escaping_its_path", status.HTTP_400_BAD_REQUEST, {"repository": "../../user"}),
            ("missing_title", status.HTTP_400_BAD_REQUEST, {"title": ""}),
            ("timestamp_that_is_not_a_number", status.HTTP_400_BAD_REQUEST, {"timestamp": "abc"}),
        ]
    )
    @patch.object(GitHubIntegration, "api_request")
    def test_refuses_to_link(self, case: str, expected_status: int, config: dict, api_request: MagicMock) -> None:
        member = User.objects.create_and_join(self.organization, "member@example.com", "password")
        integration = self._github_integration(self.team)
        if case not in ("session_this_project_never_recorded", "row_whose_recording_is_gone"):
            produce_replay_summary(team_id=self.team.pk, session_id="session-1")
        if case == "integration_of_another_team":
            integration = self._github_integration(Team.objects.create(organization=self.organization))
        elif case == "recording_the_member_is_denied":
            recording = SessionRecording.objects.create(team=self.team, session_id="session-1")
            self._deny(member, "session_recording", str(recording.id))
        elif case == "recordings_the_member_is_denied_in_the_project":
            SessionRecording.objects.create(team=self.team, session_id="session-1")
            self._deny(member, "session_recording", None)
        elif case == "integration_the_member_is_denied":
            self._deny(member, "integration", str(integration.id))
        elif case == "row_whose_recording_is_gone":
            SessionRecording.objects.create(team=self.team, session_id="session-1")
        elif case == "session_whose_row_another_team_holds":
            SessionRecording.objects.create(
                team=Team.objects.create(organization=self.organization), session_id="session-1"
            )
        self.client.force_login(member)

        response = self._create(integration.id, **{"repository": "shop", **config})

        assert response.status_code == expected_status, response.json()
        api_request.assert_not_called()
        assert not SessionRecordingExternalReference.objects.exists()
        if case == "session_this_project_never_recorded":
            assert not SessionRecording.objects.filter(session_id="session-1").exists()
