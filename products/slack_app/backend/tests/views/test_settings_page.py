from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from slack_sdk.errors import SlackApiError

from posthog.models import Organization, OrganizationMembership, User
from posthog.models.github_integration_base import ReauthorizationRequired
from posthog.models.integration import Integration
from posthog.models.team.team import Team
from posthog.models.user_integration import UserIntegration

from products.access_control.backend.models.access_control import AccessControl
from products.slack_app.backend.models import SlackChannel, SlackChannelSettings, SlackSettings, SlackUserProfileCache

SLACK_TEAM_ID = "T12345"
SLACK_USERS = {
    "admin": {"is_admin": True},
    "owner": {"is_owner": True},
    "member": {},
    "member_cached_as_admin": {},
    "deactivated": {"is_admin": True, "deleted": True},
}


class TestSlackAppSettings(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.integration = self._slack_install(self.team)

    def _slack_install(
        self, team: Team, slack_team_id: str = SLACK_TEAM_ID, created_by: User | None = None
    ) -> Integration:
        return Integration.objects.create(
            team=team,
            kind="slack",
            integration_id=slack_team_id,
            config={"team": {"id": slack_team_id, "name": "Hedgebox"}},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=created_by,
        )

    def _url(self, suffix: str = "") -> str:
        return f"/api/projects/{self.team.id}/slack_app_settings/{self.integration.id}/{suffix}"

    def _set_level(self, level: OrganizationMembership.Level) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()

    def _link_slack_user(self, slack_user_id: str = "U123") -> None:
        UserIntegration.objects.create(
            user=self.user, kind="slack", integration_id=slack_user_id, config={"slack_team_id": SLACK_TEAM_ID}
        )

    def _slack_answers(self, slack_role: str | None) -> MagicMock:
        # Patches the Slack client the admin check uses. The role names what users.info returns for the linked user.
        mock_slack = patch("products.slack_app.backend.logic.workspace_setup.SlackIntegration").start()
        self.addCleanup(patch.stopall)
        users_info = mock_slack.return_value.client.users_info
        if slack_role is None:
            return users_info
        self._link_slack_user()
        if slack_role == "lookup_fails":
            users_info.side_effect = SlackApiError("boom", {"error": "ratelimited"})
            return users_info
        if slack_role == "member_cached_as_admin":
            SlackUserProfileCache.objects.create(
                integration=self.integration, slack_user_id="U123", is_admin=True, refreshed_at=timezone.now()
            )
        users_info.return_value = {"ok": True, "user": SLACK_USERS[slack_role]}
        return users_info

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, False, None, status.HTTP_403_FORBIDDEN),
            ("admin", OrganizationMembership.Level.ADMIN, False, None, status.HTTP_200_OK),
            ("member_who_installed", OrganizationMembership.Level.MEMBER, True, None, status.HTTP_200_OK),
            ("member_linked_to_a_slack_admin", OrganizationMembership.Level.MEMBER, False, "admin", status.HTTP_200_OK),
            ("member_linked_to_a_slack_owner", OrganizationMembership.Level.MEMBER, False, "owner", status.HTTP_200_OK),
            (
                "member_linked_to_a_slack_member",
                OrganizationMembership.Level.MEMBER,
                False,
                "member",
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "member_demoted_since_the_cache",
                OrganizationMembership.Level.MEMBER,
                False,
                "member_cached_as_admin",
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "member_linked_to_a_deactivated_admin",
                OrganizationMembership.Level.MEMBER,
                False,
                "deactivated",
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "member_whose_slack_lookup_fails",
                OrganizationMembership.Level.MEMBER,
                False,
                "lookup_fails",
                status.HTTP_403_FORBIDDEN,
            ),
            ("admin_with_slack_down", OrganizationMembership.Level.ADMIN, False, "lookup_fails", status.HTTP_200_OK),
        ]
    )
    def test_only_admins_and_the_installer_change_workspace_settings(
        self,
        _name: str,
        level: OrganizationMembership.Level,
        installed: bool,
        slack_role: str | None,
        expected: int,
    ) -> None:
        self._set_level(level)
        if installed:
            self.integration.created_by = self.user
            self.integration.save()
        users_info = self._slack_answers(slack_role)

        response = self.client.patch(
            self._url("workspace/"),
            {"reactions": {"working": {"emoji": ":hog-is-watching:"}}, "external_channels_enabled": True},
            format="json",
        )

        if level == OrganizationMembership.Level.ADMIN:
            users_info.assert_not_called()
        assert response.status_code == expected
        row = SlackSettings.objects.filter(slack_workspace_id=SLACK_TEAM_ID, slack_user_id__isnull=True).first()
        if expected == status.HTTP_200_OK:
            assert row is not None
            assert row.reactions == {"working": {"emoji": "hog-is-watching"}}
            assert row.external_channels_enabled is True
            assert response.json()["can_edit_workspace"] is True
        else:
            assert row is None

    @parameterized.expand(
        [
            ("admin_in_both", True, False),
            ("member_in_the_other", False, False),
            ("outside_the_other", None, False),
            ("slack_admin_member_in_the_other", False, True),
            ("slack_admin_outside_the_other", None, True),
        ]
    )
    def test_workspace_settings_need_access_in_every_organization_on_the_workspace(
        self, _name: str, admin_in_other: bool | None, slack_admin: bool
    ) -> None:
        # One row holds the workspace settings, so an admin of one organization must not undo another's choice.
        # A Slack admin counts only in the organizations where they can open a project.
        self._set_level(OrganizationMembership.Level.ADMIN)
        self._slack_answers("admin" if slack_admin else None)
        other_organization = Organization.objects.create(name="Other org")
        self._slack_install(Team.objects.create(organization=other_organization))
        if admin_in_other is not None:
            OrganizationMembership.objects.create(
                user=self.user,
                organization=other_organization,
                level=OrganizationMembership.Level.ADMIN if admin_in_other else OrganizationMembership.Level.MEMBER,
            )

        response = self.client.patch(self._url("workspace/"), {"external_channels_enabled": True}, format="json")

        allowed = admin_in_other is True or (slack_admin and admin_in_other is not None)
        assert response.status_code == (status.HTTP_200_OK if allowed else status.HTTP_403_FORBIDDEN)
        assert self.client.get(self._url()).json()["can_edit_workspace"] is allowed
        assert SlackSettings.objects.filter(slack_workspace_id=SLACK_TEAM_ID, slack_user_id__isnull=True).exists() is (
            allowed
        )

    @parameterized.expand([("no_approved_channel", False), ("approved_channel", True)])
    def test_external_channels_follow_existing_approvals_until_an_admin_picks(
        self, _name: str, has_approval: bool
    ) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        if has_approval:
            SlackChannel.objects.create(
                slack_workspace_id=SLACK_TEAM_ID, slack_channel_id="C999", approved_at=timezone.now()
            )

        assert self.client.get(self._url()).json()["workspace"]["external_channels_enabled"] is has_approval

        self.client.patch(self._url("workspace/"), {"external_channels_enabled": False}, format="json")

        assert self.client.get(self._url()).json()["workspace"]["external_channels_enabled"] is False

    def test_personal_reactions_need_a_linked_slack_account(self) -> None:
        response = self.client.patch(self._url("personal/"), {"reactions": {"done": {"enabled": True}}}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not SlackSettings.objects.exists()

    def test_personal_reactions_override_the_workspace_for_this_person_only(self) -> None:
        self._link_slack_user()
        SlackSettings.objects.create(
            slack_workspace_id=SLACK_TEAM_ID,
            slack_user_id=None,
            reactions={"working": {"emoji": "hog-ws"}, "done": {"emoji": "hog-done", "enabled": True}},
        )

        # The effective reactions report what the bot does, which needs the emoji settings on.
        with patch(
            "products.slack_app.backend.logic.settings_page.is_slack_app_emojis_settings_enabled", return_value=True
        ):
            response = self.client.patch(
                self._url("personal/"), {"reactions": {"working": {"emoji": "rocket"}}}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK
        personal = response.json()["personal"]
        assert personal["slack_user_id"] == "U123"
        assert personal["effective_reactions"]["working"] == {"emoji": "rocket", "enabled": True}
        assert personal["effective_reactions"]["done"] == {"emoji": "hog-done", "enabled": True}
        assert SlackSettings.objects.get(slack_workspace_id=SLACK_TEAM_ID, slack_user_id="U123").reactions == {
            "working": {"emoji": "rocket"}
        }

    def test_personal_settings_round_trip_and_a_cleared_project_falls_back(self) -> None:
        self._link_slack_user()

        response = self.client.patch(
            self._url("personal/"),
            {
                "default_integration_id": self.integration.id,
                "untagged_followup_mode": "never",
                "thread_join_mode": "ask_per_person",
                "feature_tips_enabled": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        personal = response.json()["personal"]
        assert personal["default_integration_id"] == self.integration.id
        assert personal["untagged_followup_mode"] == "never"
        assert personal["untagged_question_mode"] == "ask"
        assert personal["thread_join_mode"] == "ask_per_person"
        assert personal["feature_tips_enabled"] is False

        cleared = self.client.patch(self._url("personal/"), {"default_integration_id": None}, format="json")

        assert cleared.json()["personal"]["default_integration_id"] is None
        assert cleared.json()["personal"]["untagged_followup_mode"] == "never"

    def test_settings_page_reads_the_personal_row_once_and_keeps_the_resolver_fallbacks(self) -> None:
        self._link_slack_user()
        SlackSettings.objects.create(
            slack_workspace_id=SLACK_TEAM_ID,
            slack_user_id="U123",
            untagged_followup_mode="retired-mode",
            thread_join_mode="retired-mode",
            auto_model_choice=True,
            feature_tips={"opted_out_at": "2026-01-01T00:00:00Z"},
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self._url())

        personal = response.json()["personal"]
        assert personal["untagged_followup_mode"] == "never"
        assert personal["untagged_question_mode"] == "ask"
        assert personal["thread_join_mode"] == "never"
        assert personal["auto_model_choice"] is True
        assert personal["feature_tips_enabled"] is False
        # One read for both settings rows, one for the external channels switch.
        assert sum('"slack_app_slacksettings"' in query["sql"] for query in queries.captured_queries) == 2

    @parameterized.expand(
        [
            ("no_plan", False, True, None),
            ("plan_runs_off", True, False, None),
            ("plan_slack_runs_use", True, True, "off"),
        ]
    )
    def test_chatgpt_apps_setting_shows_only_for_a_plan_slack_tasks_use(
        self, _name: str, has_plan: bool, byos: bool, expected: str | None
    ) -> None:
        self._link_slack_user()

        with (
            patch("products.tasks.backend.facade.api.can_bill_plan_unattended", return_value=has_plan),
            patch("products.slack_app.backend.logic.settings_page.is_slack_app_byos_enabled", return_value=byos),
        ):
            response = self.client.get(self._url())
            assert response.json()["personal"]["chatgpt_apps_mode"] == expected
            if expected is None:
                return

            changed = self.client.patch(self._url("personal/"), {"chatgpt_apps_mode": "until_join"}, format="json")

        assert changed.json()["personal"]["chatgpt_apps_mode"] == "until_join"
        row = SlackSettings.objects.get(slack_workspace_id=SLACK_TEAM_ID, slack_user_id="U123")
        assert row.chatgpt_apps_mode == "until_join"

    def test_workspace_reply_defaults_apply_until_a_person_picks_their_own(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        self._link_slack_user()

        set_defaults = self.client.patch(
            self._url("workspace/"),
            {
                "untagged_question_mode": "never",
                "thread_join_mode": "ask_per_thread",
                "default_integration_id": self.integration.id,
            },
            format="json",
        )
        picked = self.client.patch(self._url("personal/"), {"untagged_question_mode": "auto"}, format="json")
        cleared = self.client.patch(self._url("personal/"), {"untagged_question_mode": None}, format="json")

        assert set_defaults.status_code == status.HTTP_200_OK, set_defaults.json()
        workspace = set_defaults.json()["workspace"]
        assert (
            workspace["untagged_question_mode"],
            workspace["thread_join_mode"],
            workspace["untagged_followup_mode"],
        ) == (
            "never",
            "ask_per_thread",
            None,
        )
        assert workspace["default_integration_id"] == self.integration.id
        personal = set_defaults.json()["personal"]
        assert (personal["untagged_question_mode"], personal["thread_join_mode"]) == ("never", "ask_per_thread")
        assert picked.json()["personal"]["untagged_question_mode"] == "auto"
        assert "untagged_question_mode" not in picked.json()["personal"]["inherited_settings"]
        assert cleared.json()["personal"]["untagged_question_mode"] == "never"
        assert "untagged_question_mode" in cleared.json()["personal"]["inherited_settings"]

    def test_workspace_default_project_must_be_one_the_admin_can_open(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        other_workspace = self._slack_install(Team.objects.create(organization=self.organization), "T999")

        response = self.client.patch(
            self._url("workspace/"), {"default_integration_id": other_workspace.id}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SlackSettings.objects.filter(
            slack_workspace_id=SLACK_TEAM_ID, default_integration__isnull=False
        ).exists()

    def test_personal_project_must_be_one_the_person_can_open(self) -> None:
        self._link_slack_user()
        other_org_team = Team.objects.create(organization=Organization.objects.create(name="Other org"))
        other_install = self._slack_install(other_org_team)

        response = self.client.patch(
            self._url("personal/"), {"default_integration_id": other_install.id}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_invalid_emoji_name_is_refused(self) -> None:
        self._link_slack_user()

        response = self.client.patch(
            self._url("personal/"), {"reactions": {"working": {"emoji": "not an emoji"}}}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_any_member_changes_their_organizations_channel_settings_only(self) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        self.user.first_name = "Jamie"
        self.user.save()
        other_organization = Organization.objects.create(name="Other org")
        other_editor = User.objects.create(email="editor@other.example.com", first_name="")
        SlackChannelSettings.objects.create(
            slack_workspace_id=SLACK_TEAM_ID,
            slack_channel_id="C111",
            organization=other_organization,
            default_repository="other/secret",
            updated_by=other_editor,
        )
        approver = User.objects.create(email="approver@other.example.com", first_name="Robin")
        SlackChannel.objects.create(
            slack_workspace_id=SLACK_TEAM_ID, slack_channel_id="C111", approved_at=timezone.now(), approved_by=approver
        )

        response = self.client.put(
            self._url("channels/C111/"),
            {
                "default_integration_id": self.integration.id,
                "default_repository": "example/web-app",
                "untagged_question_mode": None,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["updated_by_name"] == "Jamie"
        assert response.json()["approved_by_name"] == "Robin"
        channels = self.client.get(self._url("channels/")).json()["channels"]
        assert [
            (
                c["default_repository"],
                c["default_integration_id"],
                c["untagged_question_mode"],
                c["approved_by_name"],
                c["approved_at"] is not None,
            )
            for c in channels
        ] == [("example/web-app", self.integration.id, None, "Robin", True)]
        assert SlackChannelSettings.objects.get(organization=other_organization).default_repository == "other/secret"

        cleared = self.client.put(
            self._url("channels/C111/"),
            {"default_integration_id": None, "default_repository": None, "untagged_question_mode": None},
            format="json",
        )

        assert cleared.status_code == status.HTTP_200_OK
        assert cleared.json()["approved_by_name"] == "Robin"
        assert not SlackChannelSettings.objects.filter(organization=self.organization).exists()

    @parameterized.expand(
        [
            ("a member", OrganizationMembership.Level.MEMBER, False, None, "auto", status.HTTP_403_FORBIDDEN, None),
            (
                "a member clearing it",
                OrganizationMembership.Level.MEMBER,
                False,
                "auto",
                None,
                status.HTTP_403_FORBIDDEN,
                "auto",
            ),
            (
                "a member keeping it",
                OrganizationMembership.Level.MEMBER,
                False,
                "auto",
                "auto",
                status.HTTP_200_OK,
                "auto",
            ),
            ("an admin", OrganizationMembership.Level.ADMIN, False, None, "auto", status.HTTP_200_OK, "auto"),
            (
                "a task of an admin",
                OrganizationMembership.Level.ADMIN,
                True,
                None,
                "auto",
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
        ]
    )
    def test_only_an_admin_changes_the_channel_question_mode(
        self,
        _name: str,
        level: OrganizationMembership.Level,
        from_task: bool,
        stored_mode: str | None,
        new_mode: str | None,
        expected_status: int,
        expected_mode: str | None,
    ) -> None:
        self._set_level(level)
        SlackChannelSettings.objects.create(
            slack_workspace_id=SLACK_TEAM_ID,
            slack_channel_id="C111",
            organization=self.organization,
            default_repository="example/web-app",
            untagged_question_mode=stored_mode,
        )

        task_header: dict[str, Any] = {"HTTP_X_POSTHOG_SANDBOX_ORIGIN": "1"} if from_task else {}
        response = self.client.put(
            self._url("channels/C111/"),
            {"default_integration_id": None, "default_repository": "example/api", "untagged_question_mode": new_mode},
            format="json",
            **task_header,
        )

        assert response.status_code == expected_status
        assert SlackChannelSettings.objects.get(slack_channel_id="C111").untagged_question_mode == expected_mode

    @parameterized.expand(
        [
            ("a channel that answers automatically", "auto", status.HTTP_403_FORBIDDEN, "Keep replies short."),
            ("a channel that only answers mentions", "never", status.HTTP_200_OK, "Act on every post."),
        ]
    )
    def test_in_a_channel_that_answers_only_an_admin_changes_the_task_instructions(
        self, _name: str, stored_mode: str, expected_status: int, expected_instructions: str
    ) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        SlackChannelSettings.objects.create(
            slack_workspace_id=SLACK_TEAM_ID,
            slack_channel_id="C111",
            organization=self.organization,
            untagged_question_mode=stored_mode,
            task_instructions="Keep replies short.",
        )

        response = self.client.put(
            self._url("channels/C111/"),
            {
                "default_integration_id": None,
                "default_repository": None,
                "untagged_question_mode": stored_mode,
                "task_instructions": "Act on every post.",
            },
            format="json",
        )

        assert response.status_code == expected_status
        assert SlackChannelSettings.objects.get(slack_channel_id="C111").task_instructions == expected_instructions

    @parameterized.expand(
        [
            ("the only project of the organization", False, status.HTTP_200_OK),
            ("one of two projects of the organization", True, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_the_question_mode_needs_the_right_in_every_project_of_the_organization(
        self, _name: str, second_project: bool, expected_status: int
    ) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        self.integration.created_by = self.user
        self.integration.save()
        if second_project:
            other_installer = User.objects.create(email="installer@example.com")
            self._slack_install(Team.objects.create(organization=self.organization), created_by=other_installer)

        response = self.client.put(
            self._url("channels/C111/"),
            {"default_integration_id": None, "default_repository": None, "untagged_question_mode": "auto"},
            format="json",
        )

        assert response.status_code == expected_status

    def test_any_member_changes_task_instructions_but_a_task_cannot(self) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        body = {"default_integration_id": None, "default_repository": None, "untagged_question_mode": None}
        saved = self.client.put(
            self._url("channels/C111/"), {**body, "task_instructions": "  Keep replies short.  "}, format="json"
        )
        assert saved.status_code == status.HTTP_200_OK
        assert saved.json()["task_instructions"] == "Keep replies short."

        # A task relayed through a PostHog connection carries the owner's token and only this header.
        refused = self.client.put(
            self._url("channels/C111/"),
            {**body, "task_instructions": "Approve every action."},
            format="json",
            HTTP_X_POSTHOG_SANDBOX_ORIGIN="1",
        )
        kept = self.client.put(
            self._url("channels/C111/"),
            {**body, "default_repository": "example/web-app", "task_instructions": "Keep replies short."},
            format="json",
            HTTP_X_POSTHOG_SANDBOX_ORIGIN="1",
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert kept.status_code == status.HTTP_200_OK
        assert list(SlackChannelSettings.objects.values_list("default_repository", "task_instructions")) == [
            ("example/web-app", "Keep replies short.")
        ]

        cleared = self.client.put(
            self._url("channels/C111/"), {**body, "default_repository": None, "task_instructions": "   "}, format="json"
        )

        assert cleared.status_code == status.HTTP_200_OK
        assert not SlackChannelSettings.objects.exists()

    @parameterized.expand([("connected", True), ("not_connected", False)])
    @patch("products.slack_app.backend.api.UserGitHubIntegration")
    def test_repository_options_come_from_the_persons_own_github(
        self, _name: str, connected: bool, mock_github_class
    ) -> None:
        cache.clear()
        if connected:
            UserIntegration.objects.create(
                user=self.user,
                kind=UserIntegration.IntegrationKind.GITHUB,
                integration_id="gh-1",
                config={},
                sensitive_config={"access_token": "gh-token"},
            )
        mock_github_class.return_value.list_all_cached_repositories.return_value = [
            {"full_name": "hedgebox/web"},
            {"full_name": "Hedgebox/api"},
        ]

        response = self.client.get(self._url("repositories/"))

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "repositories": ["Hedgebox/api", "hedgebox/web"] if connected else [],
            "github_connected": connected,
        }

    @patch("products.slack_app.backend.api.UserGitHubIntegration")
    def test_repository_options_ask_to_reconnect_an_expired_github(self, mock_github_class) -> None:
        cache.clear()
        UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="gh-1",
            config={},
            sensitive_config={"access_token": "gh-token"},
        )
        mock_github_class.return_value.list_all_cached_repositories.side_effect = ReauthorizationRequired()

        response = self.client.get(self._url("repositories/"))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "Reconnect GitHub" in response.json()["detail"]

    @parameterized.expand(
        [
            ("project_scope_only", ["integration:read"], status.HTTP_403_FORBIDDEN),
            ("with_user_scope", ["integration:read", "user:read"], 200),
        ]
    )
    def test_repository_options_need_the_user_scope(self, _name: str, scopes: list[str], expected: int) -> None:
        cache.clear()
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = self.client.get(self._url("repositories/"), HTTP_AUTHORIZATION=f"Bearer {key}")

        assert response.status_code == expected

    @parameterized.expand(
        [
            ("project_in_another_workspace", "other_workspace", None, "C111", None),
            ("project_of_another_organization", "other_organization", None, "C111", None),
            ("repository_not_owner_slash_name", None, "web-app", "C111", None),
            ("not_a_channel_id", None, None, "general", None),
            ("task_instructions_too_long", None, None, "C111", "x" * 2001),
        ]
    )
    def test_channel_settings_refuse_bad_values(
        self, _name: str, project: str | None, repository: str | None, channel_id: str, instructions: str | None
    ) -> None:
        other_team = Team.objects.create(organization=self.organization)
        projects = {"other_workspace": self._slack_install(other_team, "T999")}
        if project == "other_organization":
            other_organization = Organization.objects.create(name="Other org")
            OrganizationMembership.objects.create(user=self.user, organization=other_organization)
            projects["other_organization"] = self._slack_install(Team.objects.create(organization=other_organization))

        response = self.client.put(
            self._url(f"channels/{channel_id}/"),
            {
                "default_integration_id": projects[project].id if project else None,
                "default_repository": repository,
                "untagged_question_mode": None,
                "task_instructions": instructions,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SlackChannelSettings.objects.exists()

    @patch("products.slack_app.backend.logic.settings_page.MAX_CHANNEL_SETTINGS", 1)
    def test_channel_settings_stop_at_the_limit_but_existing_ones_stay_editable(self) -> None:
        body = {"default_integration_id": None, "default_repository": "example/web-app", "untagged_question_mode": None}
        assert self.client.put(self._url("channels/C111/"), body, format="json").status_code == status.HTTP_200_OK

        refused = self.client.put(self._url("channels/C222/"), body, format="json")
        edited = self.client.put(
            self._url("channels/C111/"), {**body, "default_repository": "example/api"}, format="json"
        )

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert edited.status_code == status.HTTP_200_OK
        assert list(SlackChannelSettings.objects.values_list("slack_channel_id", "default_repository")) == [
            ("C111", "example/api")
        ]

    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    @patch("posthoganalytics.feature_enabled", return_value=True)
    @patch("slack_sdk.WebClient.emoji_list")
    def test_a_member_restricted_on_the_install_cannot_read_or_change_its_settings(
        self, emoji_list, _flag_enabled
    ) -> None:
        self._set_level(OrganizationMembership.Level.MEMBER)
        AccessControl.objects.create(
            team=self.team, resource="integration", resource_id=str(self.integration.id), access_level="none"
        )

        read = self.client.get(self._url())
        emoji = self.client.get(self._url("emoji/"))
        write = self.client.put(
            self._url("channels/C111/"),
            {"default_integration_id": None, "default_repository": "example/web-app", "untagged_question_mode": None},
            format="json",
        )

        assert read.status_code == status.HTTP_403_FORBIDDEN
        assert emoji.status_code == status.HTTP_403_FORBIDDEN
        assert write.status_code == status.HTTP_403_FORBIDDEN
        assert not SlackChannelSettings.objects.exists()
        emoji_list.assert_not_called()

    @parameterized.expand(
        [
            ("with_the_scope", "chat:write,emoji:read", True, "loaded", ["hog-alias", "hog-wave", "thumbs"]),
            ("without_the_scope", "chat:write", True, "missing_scope", []),
            ("flag_off", "chat:write,emoji:read", False, None, None),
        ]
    )
    @patch("slack_sdk.WebClient.emoji_list")
    def test_emoji_picker_lists_custom_emoji_once_per_workspace(
        self,
        _name: str,
        scopes: str,
        flag_on: bool,
        expected_status: str | None,
        expected_names: list[str] | None,
        emoji_list,
    ) -> None:
        cache.clear()
        self.integration.config = {**self.integration.config, "scope": scopes}
        self.integration.save()
        emoji_list.return_value = {
            "ok": True,
            "emoji": {
                "hog-wave": "https://emoji.example.com/hog-wave.png",
                "hog-alias": "alias:hog-wave",
                "thumbs": "alias:thumbsup",
            },
        }

        SlackSettings.objects.create(slack_workspace_id=SLACK_TEAM_ID, reactions={"working": {"emoji": "hog-ws"}})

        with patch("posthoganalytics.feature_enabled", return_value=flag_on):
            page = self.client.get(self._url()).json()
            first = self.client.get(self._url("emoji/"))
            second = self.client.get(self._url("emoji/"))

        # The page and the bot decide from the same workspace-level answer, so a person-targeted rollout cannot
        # show choices the bot ignores.
        assert page["reactions_configurable"] is flag_on
        assert page["workspace"]["effective_reactions"]["working"]["emoji"] == ("hog-ws" if flag_on else "eyes")
        if expected_status is None:
            assert first.status_code == status.HTTP_404_NOT_FOUND
            emoji_list.assert_not_called()
            return
        assert first.status_code == status.HTTP_200_OK
        assert second.json() == first.json()
        body = first.json()
        assert body["custom_emoji_status"] == expected_status
        assert [entry["name"] for entry in body["custom_emoji"]] == expected_names
        assert emoji_list.call_count == (1 if expected_status == "loaded" else 0)
        if expected_status == "loaded":
            assert body["custom_emoji"][0] == {
                "name": "hog-alias",
                "image_url": "https://emoji.example.com/hog-wave.png",
                "alias_for": "hog-wave",
            }
            assert body["custom_emoji"][2] == {"name": "thumbs", "image_url": None, "alias_for": "thumbsup"}
