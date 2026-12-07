import json

import pytest
import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, QueryMatchingTest
from unittest.mock import patch

from django.http import HttpResponse
from django.test import override_settings
from django.utils.timezone import now

from dateutil.relativedelta import relativedelta
from parameterized import parameterized
from rest_framework import status

from posthog.api.test.test_team import create_team
from posthog.clickhouse.client import sync_execute
from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience, decode_jwt
from posthog.models.organization import OrganizationMembership
from posthog.models.share_password import SharePassword
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.user import User
from posthog.models.utils import uuid7

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard
from products.product_analytics.backend.facade.models import Insight
from products.session_replay.backend.facade.testing import produce_replay_summary
from products.session_replay.backend.models import SessionRecording
from products.session_replay.backend.models.session_recording_event import SessionRecordingViewed


class TestSessionRecordingsSharing(APIBaseTest, ClickhouseTestMixin, QueryMatchingTest):
    def setUp(self):
        super().setUp()

        sync_execute("TRUNCATE TABLE sharded_events")
        sync_execute("TRUNCATE TABLE person")
        sync_execute("TRUNCATE TABLE sharded_session_replay_events")
        SessionRecordingViewed.objects.all().delete()
        SessionRecording.objects.all().delete()

        with time_machine.travel("2023-01-01T12:00:00Z", tick=False):
            self.session_id = str(uuid7())
            self.produce_replay_summary(
                "user",
                self.session_id,
                now() - relativedelta(days=1),
                team_id=self.team.pk,
            )

    def produce_replay_summary(
        self,
        distinct_id,
        session_id,
        timestamp,
        team_id=None,
    ):
        if team_id is None:
            team_id = self.team.pk

        produce_replay_summary(
            team_id=team_id,
            session_id=session_id,
            distinct_id=distinct_id,
            first_timestamp=timestamp,
            last_timestamp=timestamp,
            ensure_analytics_event_in_session=False,
        )

    def _enable_sharing(self, session_id: str) -> str | None:
        response = self.client.patch(
            f"/api/projects/{self.team.id}/session_recordings/{session_id}/sharing",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert "access_token" in response.json()
        return response.json()["access_token"]

    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_enable_sharing_creates_access_token(self) -> None:
        token = self._enable_sharing(self.session_id)
        assert isinstance(token, str) and len(token) > 0

    @parameterized.expand(
        [
            (
                "accessing a different session ID than the one shared",
                "recording",
                lambda self: f"/api/projects/{self.team.id}/session_recordings/2",
            ),
            (
                "accessing another recording with a row in the same team",
                "recording",
                lambda self: f"/api/projects/{self.team.id}/session_recordings/{self.other_session_id}",
            ),
            (
                "accessing another recording's snapshots in the same team",
                "recording",
                lambda self: f"/api/projects/{self.team.id}/session_recordings/{self.other_session_id}/snapshots",
            ),
            (
                "accessing the list endpoint (not allowed with sharing token)",
                "recording",
                lambda self: f"/api/projects/{self.team.id}/session_recordings",
            ),
            (
                "accessing with a non-existent team ID",
                "recording",
                lambda self: "/api/projects/12345/session_recordings",
            ),
            (
                "accessing the same session from a different team",
                "recording",
                lambda self: f"/api/projects/{self.other_team.id}/session_recordings/{self.session_id}",
            ),
            (
                "accessing a recording with a dashboard's token",
                "dashboard",
                lambda self: f"/api/projects/{self.team.id}/session_recordings/{self.session_id}",
            ),
            (
                "accessing a recording's snapshots with an insight's token",
                "insight",
                lambda self: f"/api/projects/{self.team.id}/session_recordings/{self.session_id}/snapshots",
            ),
        ]
    )
    @override_settings(REPLAY_PROXY_JWT_SECRET="replay-proxy-key")
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_sharing_token_forbidden_access_scenarios(self, _name: str, shared: str, url_builder) -> None:
        self.other_team = create_team(organization=self.organization)
        self.other_session_id = str(uuid7())
        self.produce_replay_summary("other_user", self.other_session_id, now() - relativedelta(days=1))
        SessionRecording.objects.create(team=self.team, session_id=self.other_session_id)

        if shared == "recording":
            token = self._enable_sharing(self.session_id)
        else:
            shared_object = (
                Dashboard.objects.create(team=self.team)
                if shared == "dashboard"
                else Insight.objects.create(team=self.team)
            )
            token = SharingConfiguration.objects.create(
                team=self.team, enabled=True, **{shared: shared_object}
            ).access_token

        self.client.logout()

        response = self.client.get(f"{url_builder(self)}?sharing_access_token={token}")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def _share(self, auth_method: str) -> tuple[str, str | None]:
        token = self._enable_sharing(self.session_id)
        assert token is not None
        if auth_method == "access_token":
            return token, None

        sharing_configuration = SharingConfiguration.objects.get(access_token=token)
        sharing_configuration.password_required = True
        sharing_configuration.save()
        share_password, _ = SharePassword.create_password(
            sharing_configuration=sharing_configuration, created_by=self.user
        )
        return token, sharing_configuration.generate_password_protected_token(share_password)

    def _send_share_credential(self, transport: str, token: str, share_jwt: str | None) -> tuple[str, dict[str, str]]:
        self.client.logout()
        if transport == "access_token":
            return f"?sharing_access_token={token}", {}
        assert share_jwt is not None
        if transport == "cookie":
            self.client.cookies["posthog_sharing_token"] = share_jwt
            return "", {}
        return "", {"authorization": f"Bearer {share_jwt}"}

    @parameterized.expand([("access_token",), ("bearer",), ("cookie",)])
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_sharing_token_allows_authorized_access(self, transport: str) -> None:
        token, share_jwt = self._share("access_token" if transport == "access_token" else "password")
        query, headers = self._send_share_credential(transport, token, share_jwt)

        response = self.client.get(
            f"/api/projects/{self.team.id}/session_recordings/{self.session_id}{query}", headers=headers
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        assert response.json() == {
            "id": self.session_id,
            "recording_duration": 0,
            "start_time": "2022-12-31T12:00:00Z",
            "end_time": "2022-12-31T12:00:00Z",
        }

    @parameterized.expand(
        [
            ("access_token", ""),
            ("bearer", ""),
            ("cookie", ""),
            ("access_token", ".json"),
            ("cookie", ".json"),
        ]
    )
    @patch("posthog.api.sharing.render_template")
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_shared_page_embeds_only_shared_recording_fields(
        self, transport: str, suffix: str, mock_render_template
    ) -> None:
        mock_render_template.return_value = HttpResponse("")
        token, share_jwt = self._share("access_token" if transport == "access_token" else "password")
        _, headers = self._send_share_credential(transport, token, share_jwt)

        response = self.client.get(f"/shared/{token}{suffix}", headers=headers)
        assert response.status_code == status.HTTP_200_OK

        if suffix == ".json":
            exported_data = response.json()
        else:
            exported_data = json.loads(mock_render_template.call_args.kwargs["context"]["exported_data"])
        assert exported_data["recording"] == {
            "id": self.session_id,
            "recording_duration": None,
            "start_time": None,
            "end_time": None,
        }

    @override_settings(REPLAY_PROXY_JWT_SECRET="replay-proxy-key")
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_sharing_token_allows_snapshot_access(self) -> None:
        token = self._enable_sharing(self.session_id)

        self.client.logout()

        response = self.client.get(
            f"/api/projects/{self.team.id}/session_recordings/{self.session_id}/snapshots?sharing_access_token={token}"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        proxy_claims = decode_jwt(
            response.json()["replay_proxy_token"],
            PosthogJwtAudience.REPLAY_PROXY,
            verification_keys=["replay-proxy-key"],
        )
        assert proxy_claims["team_id"] == self.team.id


@pytest.mark.ee
class TestSessionRecordingsSharingAccessControl(APIBaseTest, ClickhouseTestMixin, QueryMatchingTest):
    def setUp(self):
        super().setUp()

        sync_execute("TRUNCATE TABLE sharded_session_replay_events")
        SessionRecording.objects.all().delete()

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        self.member_user = User.objects.create_and_join(self.organization, "member@posthog.com", "testtest")

        with time_machine.travel("2023-01-01T12:00:00Z", tick=False):
            self.session_id = str(uuid7())
            produce_replay_summary(
                team_id=self.team.pk,
                session_id=self.session_id,
                distinct_id="user",
                first_timestamp=now() - relativedelta(days=1),
                last_timestamp=now() - relativedelta(days=1),
                ensure_analytics_event_in_session=False,
            )

    def _grant_recording_access(self, access_level: str) -> None:
        membership = OrganizationMembership.objects.get(user=self.member_user, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="session_recording",
            resource_id=None,
            access_level=access_level,
            organization_member=membership,
        )

    def _grant_sharing_configuration_access(self, access_level: str) -> None:
        membership = OrganizationMembership.objects.get(user=self.member_user, organization=self.organization)
        AccessControl.objects.create(
            team=self.team,
            resource="sharing_configuration",
            resource_id=None,
            access_level=access_level,
            organization_member=membership,
        )

    @parameterized.expand(
        [
            ("viewer", status.HTTP_403_FORBIDDEN, False),
            ("editor", status.HTTP_200_OK, True),
        ]
    )
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_refreshing_a_never_shared_recording_needs_editor_access_before_its_row_exists(
        self, access_level: str, expected_status: int, row_created: bool
    ) -> None:
        self._grant_recording_access(access_level)
        self.client.force_login(self.member_user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/session_recordings/{self.session_id}/sharing/refresh"
        )

        assert response.status_code == expected_status, response.json()
        assert SessionRecording.objects.filter(team=self.team, session_id=self.session_id).exists() is row_created

    @parameterized.expand(
        [
            ("viewer", None, status.HTTP_403_FORBIDDEN),
            ("editor", None, status.HTTP_200_OK),
            # A recording with a row is judged by its own rule, which overrides project-wide editor access.
            ("editor", "viewer", status.HTTP_403_FORBIDDEN),
            ("editor", "editor", status.HTTP_200_OK),
        ]
    )
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_enable_sharing_requires_editor_access(
        self, access_level: str, recording_access_level: str | None, expected_status: int
    ) -> None:
        self._grant_recording_access(access_level)
        if recording_access_level is not None:
            recording = SessionRecording.objects.create(team=self.team, session_id=self.session_id)
            AccessControl.objects.create(
                team=self.team,
                resource="session_recording",
                resource_id=str(recording.id),
                access_level=recording_access_level,
                organization_member=OrganizationMembership.objects.get(
                    user=self.member_user, organization=self.organization
                ),
            )
        self.client.force_login(self.member_user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/session_recordings/{self.session_id}/sharing",
            {"enabled": True},
        )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("viewer", status.HTTP_403_FORBIDDEN),
            ("editor", status.HTTP_200_OK),
        ]
    )
    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_enable_sharing_requires_editor_access_to_sharing_configuration_resource(
        self, access_level: str, expected_status: int
    ) -> None:
        # Editor access to the recording itself must not be sufficient on its own - the
        # sharing_configuration resource is gated independently, so an org can restrict who is
        # allowed to manage sharing without touching who can edit the underlying recording.
        self._grant_recording_access("editor")
        self._grant_sharing_configuration_access(access_level)
        self.client.force_login(self.member_user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/session_recordings/{self.session_id}/sharing",
            {"enabled": True},
        )

        assert response.status_code == expected_status, response.json()

    @time_machine.travel("2023-01-01T12:00:00Z", tick=False)
    def test_sharing_response_exposes_user_access_level(self) -> None:
        self.client.force_login(self.member_user)

        response = self.client.get(f"/api/projects/{self.team.id}/session_recordings/{self.session_id}/sharing")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["user_access_level"] == "editor"
