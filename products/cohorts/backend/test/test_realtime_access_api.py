from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.models.instance_setting import override_instance_config
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.test.id_jag import id_jag_access_token

from products.access_control.backend.models.access_control import AccessControl
from products.cohorts.backend.models.cohort import Cohort
from products.cohorts.backend.models.realtime_request import (
    RealtimeCohortRequest,
    RealtimeCohortRequestKind,
    RealtimeCohortRequestState,
)
from products.cohorts.backend.models.team_access import (
    RealtimeCohortAccessPurpose,
    RealtimeCohortLevel,
    RealtimeCohortTeamAccess,
)


@override_settings(
    REALTIME_COHORT_TEAM_ALLOWLIST="none",
    BEHAVIORAL_BACKFILL_MERGE_GATE_ATTESTED=True,
    BEHAVIORAL_BACKFILL_DURABILITY_ATTESTED=True,
    BEHAVIORAL_BACKFILL_PERSON_SIZING_ATTESTED=True,
    BEHAVIORAL_BACKFILL_PERSON_TTL_ATTESTED=True,
    BEHAVIORAL_BACKFILL_PERSON_TOPIC_BYTES_BUDGET=1_000_000,
)
class TestRealtimeCohortsJoinAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(override_instance_config("REALTIME_COHORT_JOIN_OPEN", True))

    def _join(self, team_id: int | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        response = self.client.post(f"/api/projects/{team_id or self.team.id}/realtime_cohorts/join/", headers=headers)
        return response.status_code, response.json()

    def _requests(self) -> list[tuple[str, str, int | None]]:
        return list(
            RealtimeCohortRequest.objects.for_team(self.team.id).values_list("kind", "state", "requested_by_id")
        )

    @parameterized.expand([("project",), ("child_environment",)])
    @mock.patch("products.cohorts.backend.presentation.realtime_access.report_user_action")
    def test_a_join_files_one_request_for_the_root_project_and_a_repeat_files_none(
        self, joined_from: str, report_user_action: mock.MagicMock
    ) -> None:
        team_id = (
            Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team).id
            if joined_from == "child_environment"
            else self.team.id
        )

        assert self.client.get(f"/api/projects/{team_id}/realtime_cohorts/join/").json() == {"state": "available"}
        assert self._requests() == []

        first = self._join(team_id)
        repeat = self._join(team_id)

        assert first == repeat == (200, {"state": "setting_up"})
        assert self._requests() == [(RealtimeCohortRequestKind.ENABLE, RealtimeCohortRequestState.QUEUED, self.user.id)]
        assert [call.args[1] for call in report_user_action.call_args_list] == ["realtime cohorts join requested"]
        assert self.client.get(f"/api/projects/{team_id}/realtime_cohorts/join/").json() == {"state": "setting_up"}

    @parameterized.expand(
        [
            ("join_closed", "not_open"),
            # The env list serves the project to the users the rollout flag picks, so a row would change nothing.
            ("env_listed", "refused"),
            ("load_test_row", "refused"),
            ("serving_beta_row", "serving"),
        ]
    )
    def test_a_join_the_project_cannot_take_files_nothing(self, name: str, state: str) -> None:
        if name == "join_closed":
            self.enterContext(override_instance_config("REALTIME_COHORT_JOIN_OPEN", False))
        elif name == "env_listed":
            self.enterContext(override_settings(REALTIME_COHORT_TEAM_ALLOWLIST=str(self.team.id)))
        elif name == "serving_beta_row":
            RealtimeCohortTeamAccess.objects.create(
                team=self.team, level=RealtimeCohortLevel.SERVING, purpose=RealtimeCohortAccessPurpose.BETA
            )
            RealtimeCohortTeamAccess.objects.filter(team=self.team).update(
                changed_at=timezone.now() - timedelta(minutes=1)
            )
        else:
            RealtimeCohortTeamAccess.objects.create(
                team=self.team, level=RealtimeCohortLevel.PROCESSING, purpose=RealtimeCohortAccessPurpose.LOAD_TEST
            )

        assert self._join() == (200, {"state": state})
        assert self._requests() == []

    def _join_as(self, caller: str) -> int:
        if caller == "app_session":
            return self._join()[0]
        if caller == "impersonated_session":
            self.enterContext(mock.patch("posthog.helpers.impersonation.is_impersonated_session", return_value=True))
            return self._join()[0]
        if caller == "background_job_jwt":
            token = encode_jwt({"id": self.user.id}, timedelta(minutes=5), PosthogJwtAudience.IMPERSONATED_USER)
        elif caller == "id_jag_token":
            token = id_jag_access_token(self.user, self.organization, "cohort:write")
        elif caller in ("oauth_token", "impersonated_oauth_token"):
            application = OAuthApplication.objects.create(
                name="MCP client",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                algorithm="RS256",
                user=self.user,
            )
            token = OAuthAccessToken.objects.create(
                user=self.user,
                application=application,
                token=f"pha_realtime_join_{caller}",
                scope="cohort:write",
                expires=timezone.now() + timedelta(hours=1),
                impersonated_by=(
                    User.objects.create_user(email="staff@example.com", password="x", first_name="Staff")
                    if caller == "impersonated_oauth_token"
                    else None
                ),
            ).token
        else:
            token = self.create_personal_api_key_with_scopes(
                ["cohort:read" if caller == "read_only_api_key" else "cohort:write"]
            )
        self.client.logout()
        return self._join(headers={"authorization": f"Bearer {token}"})[0]

    @parameterized.expand(
        [
            ("write_api_key", 200),
            ("oauth_token", 200),
            ("id_jag_token", 200),
            ("read_only_api_key", 403),
            ("impersonated_session", 403),
            ("impersonated_oauth_token", 403),
            ("background_job_jwt", 403),
        ]
    )
    def test_a_member_joins_from_the_app_or_with_a_write_token(self, caller: str, status: int) -> None:
        assert self._join_as(caller) == status
        assert len(self._requests()) == (1 if status == 200 else 0)

    @parameterized.expand(
        [
            ("viewer", False, "app_session", 200),
            ("viewer", False, "write_api_key", 403),
            ("editor", False, "write_api_key", 200),
            ("none", False, "app_session", 403),
            ("none", True, "app_session", 403),
        ]
    )
    def test_a_member_joins_with_view_access_in_the_app_or_edit_access_with_a_token(
        self, access_level: str, one_cohort_shared: bool, caller: str, status: int
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        AccessControl.objects.create(
            team=self.team,
            resource="cohort",
            access_level=access_level,
            organization_member=self.organization_membership,
        )
        if one_cohort_shared:
            AccessControl.objects.create(
                team=self.team,
                resource="cohort",
                resource_id=str(Cohort.objects.create(team=self.team, name="Shared").id),
                access_level="viewer",
                organization_member=self.organization_membership,
            )

        assert self._join_as(caller) == status
        assert len(self._requests()) == (1 if status == 200 else 0)
