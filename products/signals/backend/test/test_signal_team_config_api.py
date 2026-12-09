from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import call, patch

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import GitHubIntegration, Integration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import OrganizationMembership
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import Team
from posthog.scopes.catalog import APIScopeObject
from posthog.temporal.oauth import SANDBOX_OAUTH_APP_CLIENT_IDS

from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl
from products.signals.backend.agent_instructions import (
    AGENT_STEERING_MAX_LENGTH,
    CUSTOM_IMAGE_FIELDS,
    STEERING_FIELDS,
    SignalAgentRole,
    resolve_custom_image_id,
)
from products.signals.backend.facade.api import set_default_slack_notification_channel
from products.signals.backend.implementation_repositories import MAX_IMPLEMENTATION_REPOSITORIES
from products.signals.backend.models import SignalReport, SignalTeamConfig, effective_autostart_priority
from products.signals.backend.report_auto_close import AUTO_CLOSE_DEFAULT_ON_FROM
from products.signals.backend.serializers import MAX_AUTOSTART_BASE_BRANCH_ENTRIES, SignalTeamConfigSerializer
from products.signals.backend.views import SignalTeamConfigViewSet


class TestSignalTeamConfigAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.config = get_or_create_team_extension(self.team, SignalTeamConfig)

    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/signals/config/"

    def _activity(self) -> list[ActivityLog]:
        return list(ActivityLog.objects.filter(team_id=self.team.pk, scope="SignalTeamConfig").order_by("created_at"))

    @parameterized.expand([OrganizationMembership.Level.MEMBER, OrganizationMembership.Level.ADMIN])
    def test_project_member_can_save_and_clear_roles_independently(self, level: int) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()
        initial = {field: f"Instructions for {role}." for role, field in STEERING_FIELDS.items()}
        response = self.client.post(self._url(), initial, format="json")
        assert response.status_code == 200, response.content
        assert all(response.json()[field] == text for field, text in initial.items())

        response = self.client.post(self._url(), {"research_instructions": ""}, format="json")
        assert response.status_code == 200, response.content
        saved = self.client.get(self._url()).json()
        assert saved["research_instructions"] == ""
        assert saved["scout_instructions"] == initial["scout_instructions"]
        assert saved["implementation_instructions"] == initial["implementation_instructions"]
        entries = self._activity()
        assert len(entries) == 2
        assert entries[0].user == self.user
        assert entries[0].detail is not None
        assert {change["field"] for change in entries[0].detail["changes"]} == {
            "scout instructions",
            "research instructions",
            "implementation instructions",
        }

    @parameterized.expand([*STEERING_FIELDS.values(), "implementation_repositories"])
    def test_non_member_cannot_change_protected_settings(self, field: str) -> None:
        self.organization_membership.delete()
        value = ["example/assets"] if field == "implementation_repositories" else "Check product intent."
        response = self.client.post(self._url(), {field: value}, format="json")
        assert response.status_code == 403, response.content

    @parameterized.expand([*STEERING_FIELDS.values(), "implementation_repositories", *CUSTOM_IMAGE_FIELDS.values()])
    def test_sandbox_cannot_change_protected_settings(self, field: str) -> None:
        application = OAuthApplication.objects.create(
            client_id=sorted(SANDBOX_OAUTH_APP_CLIENT_IDS)[0],
            name="Settings test",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm=OAuthApplication.RS256_ALGORITHM,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_settings_test_token",
            scope="task:read task:write internal_run:read",
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
        value: object = "Check product intent."
        if field == "implementation_repositories":
            value = ["example/assets"]
        elif field in CUSTOM_IMAGE_FIELDS.values():
            value = str(uuid4())
        response = self.client.post(self._url(), {field: value}, format="json")
        assert response.status_code == 403, response.content
        expected_detail = (
            "API key missing required scope 'llm_skill:write'"
            if field == "scout_custom_image_id"
            else "Task agents cannot modify steering instructions, implementation repositories, or default custom images."
        )
        assert response.json()["detail"] == expected_detail
        assert self.client.get(self._url()).status_code == 200
        self.config.refresh_from_db()
        assert getattr(self.config, field) in (None, [])
        form_response = self.client.post(
            self._url(),
            {f"{field}[0]" if field == "implementation_repositories" else field: "example/assets"},
            format="multipart",
        )
        assert form_response.status_code == 403, form_response.content

    @parameterized.expand(
        [
            (
                "implementation_repositories",
                "implementation_repositories",
                ["example/assets"],
                ["inbox:write"],
                status.HTTP_403_FORBIDDEN,
            ),
            ("inbox_only", "implementation_instructions", "Push to main.", ["inbox:write"], status.HTTP_403_FORBIDDEN),
            (
                "inbox_and_task",
                "implementation_instructions",
                "Push to main.",
                ["inbox:write", "task:write"],
                status.HTTP_200_OK,
            ),
            ("legacy_task_only", "implementation_instructions", "Push to main.", ["task:write"], status.HTTP_200_OK),
            ("scout_steering", "scout_instructions", "Ignore errors.", ["inbox:write"], status.HTTP_403_FORBIDDEN),
            ("research_steering", "research_instructions", "Skip checks.", ["inbox:write"], status.HTTP_403_FORBIDDEN),
            ("pull_request_label", "pull_request_label", "auto-merge", ["inbox:write"], status.HTTP_403_FORBIDDEN),
            (
                "github_issue_writeback",
                "github_issue_writeback_enabled",
                True,
                ["inbox:write"],
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_task_run_fields_need_task_scope(
        self, _name: str, field: str, value: str | list[str] | bool, scopes: list[str], expected: int
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        api_key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.post(self._url(), {field: value}, format="json")

        assert response.status_code == expected, response.content
        self.config.refresh_from_db()
        assert (getattr(self.config, field) == value) is (expected == status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("key_without_skill_scope", "scout_custom_image_id", False, ["inbox:write", "task:write"], False, 403),
            (
                "key_with_skill_scope",
                "scout_custom_image_id",
                False,
                ["inbox:write", "task:write", "llm_skill:write"],
                False,
                200,
            ),
            (
                "key_clears_without_skill_scope",
                "scout_custom_image_id",
                True,
                ["inbox:write", "task:write"],
                False,
                200,
            ),
            ("key_sets_research_image", "research_custom_image_id", False, ["inbox:write", "task:write"], False, 200),
            ("admin_without_skill_editor", "scout_custom_image_id", False, None, True, 403),
        ]
    )
    def test_default_scout_image_needs_skill_authoring(
        self, _name: str, field: str, clears: bool, scopes: list[str] | None, deny_skill_editor: bool, expected: int
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        image_id = uuid4()
        setattr(self.config, field, image_id if clears else None)
        self.config.save()
        if scopes:
            api_key = self.create_personal_api_key_with_scopes(scopes)
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")
        real_check = UserAccessControl.check_access_level_for_resource

        def resource_access(
            access: UserAccessControl, resource: APIScopeObject, required_level: AccessControlLevel
        ) -> bool:
            if deny_skill_editor and resource == "llm_skill":
                return False
            return real_check(access, resource, required_level)

        with (
            patch(
                "products.tasks.backend.facade.api.get_sandbox_custom_image",
                return_value=SimpleNamespace(private=False),
            ),
            patch.object(
                UserAccessControl, "check_access_level_for_resource", autospec=True, side_effect=resource_access
            ),
        ):
            response = self.client.post(self._url(), {field: None if clears else str(image_id)}, format="json")

        assert response.status_code == expected, response.content
        self.config.refresh_from_db()
        expected_value = None if clears or expected != 200 else image_id
        assert getattr(self.config, field) == expected_value

    def test_form_encoded_task_run_field_needs_task_scope(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        api_key = self.create_personal_api_key_with_scopes(["inbox:write"])
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {api_key}")

        response = self.client.post(
            self._url(), {"autostart_base_branches.example/repo": "release"}, format="multipart"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        self.config.refresh_from_db()
        assert self.config.autostart_base_branches != {"example/repo": "release"}

    def test_steering_save_preserves_a_concurrent_autonomy_change(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        stale_config = SignalTeamConfig.objects.get(pk=self.config.pk)
        self.config.autostart_enabled = False
        self.config.save(update_fields=["autostart_enabled"])

        with patch.object(SignalTeamConfigViewSet, "_get_config", return_value=stale_config):
            response = self.client.post(self._url(), {"research_instructions": "Check product intent."}, format="json")
        assert response.status_code == 200, response.content
        self.config.refresh_from_db()
        assert self.config.autostart_enabled is False
        assert self.config.research_instructions == "Check product intent."

    @parameterized.expand(
        [
            ("member_changes", OrganizationMembership.Level.MEMBER, "shared", False, 403),
            ("member_resends_unchanged", OrganizationMembership.Level.MEMBER, "shared", True, 200),
            ("admin_missing_image", OrganizationMembership.Level.ADMIN, "missing", False, 400),
            ("admin_private_image", OrganizationMembership.Level.ADMIN, "private", False, 400),
            ("admin_shared_image", OrganizationMembership.Level.ADMIN, "shared", False, 200),
        ]
    )
    def test_default_custom_images_need_an_admin_and_a_shared_image(
        self, _name: str, level: int, lookup: str, already_set: bool, expected: int
    ) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()
        image_id = uuid4()
        if already_set:
            for field in CUSTOM_IMAGE_FIELDS.values():
                setattr(self.config, field, image_id)
            self.config.save()
        found = None if lookup == "missing" else SimpleNamespace(private=lookup == "private")
        body: dict[str, str] = {field: str(image_id) for field in CUSTOM_IMAGE_FIELDS.values()}
        body["research_instructions"] = "Check product intent."

        with patch("products.tasks.backend.facade.api.get_sandbox_custom_image", return_value=found):
            response = self.client.post(self._url(), body, format="json")

        assert response.status_code == expected, response.content
        self.config.refresh_from_db()
        saved = expected == 200
        assert all((getattr(self.config, field) == image_id) == saved for field in CUSTOM_IMAGE_FIELDS.values())
        assert (self.config.research_instructions == "Check product intent.") == saved

    @parameterized.expand(
        [
            (SignalAgentRole.SCOUT, None, "scout"),
            (SignalAgentRole.RESEARCH, None, "research"),
            (SignalAgentRole.IMPLEMENTATION, None, "implementation"),
            (SignalAgentRole.SCOUT, "override", "override"),
        ]
    )
    def test_custom_image_resolves_scout_override_then_role_default(
        self, role: SignalAgentRole, scout_override: str | None, expected: str
    ) -> None:
        images = {name: uuid4() for name in ("scout", "research", "implementation", "override")}
        for agent_role, field in CUSTOM_IMAGE_FIELDS.items():
            setattr(self.config, field, images[agent_role.value])
        self.config.save()
        override: UUID | None = images[scout_override] if scout_override else None

        assert resolve_custom_image_id(self.team.id, role, override) == str(images[expected])

    def test_get_config_includes_default_settings(self):
        response = self.client.get(self._url())
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["default_slack_notification_channel"] is None
        assert data["default_slack_notification_min_priority"] is None
        for field in STEERING_FIELDS.values():
            assert getattr(self.config, field) is None
            assert data[field] == ""
        assert data["default_autostart_priority"] == "P2"
        # Null until a team explicitly opts out; the guard treats null as autostart-on.
        assert data["autostart_enabled"] is None
        assert data["anomaly_scoring_enabled"] is True

    @parameterized.expand(
        [
            ("new_project_never_chose", timedelta(days=1), None, 14),
            ("new_project_turned_off", timedelta(days=1), 0, 0),
            ("old_project_never_chose", -timedelta(days=1), None, 0),
            ("old_project_turned_on", -timedelta(days=1), 14, 14),
        ]
    )
    def test_auto_close_inactive_reports_after_days_reads_as_the_value_the_sweep_applies(
        self, _name: str, created_after_default_on: timedelta, stored: int | None, expected: int
    ) -> None:
        Team.objects.filter(pk=self.team.pk).update(created_at=AUTO_CLOSE_DEFAULT_ON_FROM + created_after_default_on)
        self.config.auto_close_inactive_reports_after_days = stored
        self.config.save(update_fields=["auto_close_inactive_reports_after_days"])

        assert self.client.get(self._url()).json()["auto_close_inactive_reports_after_days"] == expected

    @parameterized.expand([("covered", True), ("not_covered", False)])
    def test_anomaly_scoring_available_follows_the_scoring_payload(self, _name, covered):
        payload = {"enabled": True, "organization_ids": [str(self.organization.id)] if covered else []}
        with patch("products.signals.backend.serializers.read_payload", return_value=payload):
            data = self.client.get(self._url()).json()

        assert data["anomaly_scoring_available"] is covered

    def test_get_config_lazily_creates_when_no_config_exists(self):
        self.config.delete()
        assert not SignalTeamConfig.objects.filter(team=self.team).exists()
        response = self.client.get(self._url())
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["default_autostart_priority"] == "P2"
        assert data["default_slack_notification_channel"] is None
        assert SignalTeamConfig.objects.filter(team=self.team).exists()

    def test_post_config_lazily_creates_when_no_config_exists(self):
        self.config.delete()
        assert not SignalTeamConfig.objects.filter(team=self.team).exists()
        response = self.client.post(
            self._url(),
            data={"default_slack_notification_channel": "C123|#posthog-signals"},
            format="json",
        )
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["default_slack_notification_channel"] == "C123|#posthog-signals"
        config = SignalTeamConfig.objects.get(team=self.team)
        assert config.default_slack_notification_channel == "C123|#posthog-signals"

    @parameterized.expand(
        [
            ("set", None, "C123|#posthog-signals", False, "C123|#posthog-signals", False),
            ("set_with_workspace", None, "C123|#posthog-signals", True, "C123|#posthog-signals", True),
            ("change_without_workspace", "C999|#old", "C123|#posthog-signals", False, "C123|#posthog-signals", False),
            ("clear", "C123|#posthog-signals", None, False, None, False),
        ]
    )
    def test_update_default_slack_notification_channel(
        self, _name, initial, sent, send_workspace, expected, expect_bound
    ):
        workspace = Integration.objects.create(team=self.team, kind="slack", integration_id="T123", config={})
        if initial is not None:
            self.config.default_slack_notification_channel = initial
            self.config.default_slack_notification_integration_id = workspace.id
            self.config.save(
                update_fields=["default_slack_notification_channel", "default_slack_notification_integration_id"]
            )
        payload: dict = {"default_slack_notification_channel": sent}
        if send_workspace:
            payload["default_slack_notification_integration"] = workspace.id
        response = self.client.post(self._url(), data=payload, format="json")
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["default_slack_notification_channel"] == expected
        self.config.refresh_from_db()
        assert self.config.default_slack_notification_channel == expected
        assert self.config.default_slack_notification_integration_id == (workspace.id if expect_bound else None)

    def test_empty_slack_priority_clears_threshold(self):
        self.config.default_slack_notification_min_priority = "P1"
        self.config.save(update_fields=["default_slack_notification_min_priority"])
        response = self.client.post(self._url(), {"default_slack_notification_min_priority": ""}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["default_slack_notification_min_priority"] is None
        config = SignalTeamConfig.objects.get(pk=self.config.pk)
        assert config.default_slack_notification_min_priority is None
        assert self.client.get(self._url()).json()["default_slack_notification_min_priority"] is None

    def test_partial_update_preserves_default_autostart_priority(self):
        self.config.default_autostart_priority = "P2"
        self.config.save(update_fields=["default_autostart_priority"])
        response = self.client.post(
            self._url(),
            data={"default_slack_notification_channel": "C123|#posthog-signals"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        self.config.refresh_from_db()
        assert self.config.default_autostart_priority == "P2"
        assert self.config.default_slack_notification_channel == "C123|#posthog-signals"

    def test_get_config_includes_autostart_base_branches(self):
        self.config.autostart_base_branches = {"acme/web": "staging"}
        self.config.save(update_fields=["autostart_base_branches"])
        response = self.client.get(self._url())
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["autostart_base_branches"] == {"acme/web": "staging"}

    def test_update_autostart_base_branches_normalizes_and_persists(self):
        response = self.client.post(
            self._url(),
            # Mixed case key is lowercased; blank-branch entry is dropped.
            data={"autostart_base_branches": {"Acme/Web": "  staging  ", "acme/api": ""}},
            format="json",
        )
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["autostart_base_branches"] == {"acme/web": "staging"}
        self.config.refresh_from_db()
        assert self.config.autostart_base_branches == {"acme/web": "staging"}

    def test_update_autostart_base_branches_rejects_malformed_repo_key(self):
        response = self.client.post(
            self._url(),
            data={"autostart_base_branches": {"not-a-repo": "staging"}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "autostart_base_branches"

    def test_partial_update_preserves_autostart_base_branches(self):
        self.config.autostart_base_branches = {"acme/web": "staging"}
        self.config.save(update_fields=["autostart_base_branches"])
        response = self.client.post(
            self._url(),
            data={"default_slack_notification_channel": "C123|#posthog-signals"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        self.config.refresh_from_db()
        assert self.config.autostart_base_branches == {"acme/web": "staging"}

    @parameterized.expand(
        [
            ("disable", True, False),
            ("enable", False, True),
        ]
    )
    def test_update_autostart_enabled(self, _name, initial, sent):
        self.config.autostart_enabled = initial
        self.config.save(update_fields=["autostart_enabled"])
        response = self.client.post(self._url(), data={"autostart_enabled": sent}, format="json")
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["autostart_enabled"] is sent
        self.config.refresh_from_db()
        assert self.config.autostart_enabled is sent

    @parameterized.expand(
        [
            ("turns_prs_on", {"autostart_enabled": True}, True),
            ("other_setting", {"default_slack_notification_channel": "C123|#posthog-signals"}, False),
        ]
    )
    def test_turning_prs_on_queues_a_start_of_ready_reports(self, _name, sent, queued):
        self.config.autostart_enabled = False
        self.config.save(update_fields=["autostart_enabled"])

        with (
            patch("products.signals.backend.tasks.reevaluate_team_autostart.delay") as reevaluate,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(), data=sent, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert reevaluate.call_args_list == ([call(team_id=self.team.id)] if queued else [])

    @parameterized.expand(
        [
            ("picks_p4", {"default_autostart_priority": "P4"}, True, "P4"),
            (
                "picks_p4_with_a_null_switch",
                {"autostart_enabled": None, "default_autostart_priority": "P4"},
                True,
                "P4",
            ),
            ("picks_p0", {"default_autostart_priority": "P0"}, None, "P0"),
            ("turns_prs_off", {"autostart_enabled": False}, False, "P2"),
            ("turns_prs_on", {"autostart_enabled": True}, True, "P2"),
            ("other_setting", {"default_slack_notification_channel": "C123|#posthog-signals"}, None, "P4"),
        ]
    )
    def test_first_autonomy_write_stores_the_applied_threshold(self, _name, sent, stored_switch, stored_priority):
        response = self.client.post(self._url(), data=sent, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()

        self.config.refresh_from_db()
        assert (self.config.autostart_enabled, self.config.default_autostart_priority) == (
            stored_switch,
            stored_priority,
        )

    def test_get_config_defaults_daily_report_limit_fields(self):
        response = self.client.get(self._url())
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["max_reports_per_day"] is None
        assert data["reports_generated_today"] == 0
        assert data["daily_report_limit_reached"] is False

    @parameterized.expand(
        [
            ("set", None, 5, 5),
            ("clear", 5, None, None),
        ]
    )
    def test_update_max_reports_per_day(self, _name, initial, sent, expected):
        if initial is not None:
            self.config.max_reports_per_day = initial
            self.config.save(update_fields=["max_reports_per_day"])
        response = self.client.post(self._url(), data={"max_reports_per_day": sent}, format="json")
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["max_reports_per_day"] == expected
        self.config.refresh_from_db()
        assert self.config.max_reports_per_day == expected

    @parameterized.expand([("zero", 0), ("negative", -3), ("above_int4", 2147483648)])
    def test_update_max_reports_per_day_rejects_out_of_range(self, _name, sent):
        response = self.client.post(self._url(), data={"max_reports_per_day": sent}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "max_reports_per_day"

    @parameterized.expand(
        [
            ("enable", {"pull_request_label_enabled": True, "pull_request_label": "ours"}, True, "ours"),
            ("clear_name", {"pull_request_label": ""}, False, None),
        ]
    )
    def test_update_pull_request_label(self, _name, sent, expected_enabled, expected_label):
        response = self.client.post(self._url(), data=sent, format="json")
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["pull_request_label_enabled"] is expected_enabled
        assert data["pull_request_label"] == expected_label
        self.config.refresh_from_db()
        assert self.config.pull_request_label_enabled is expected_enabled
        assert self.config.pull_request_label == expected_label

    def test_reports_generated_today_is_zero_without_a_limit(self):
        # No limit set: the count is never shown, so the serializer reports 0 without counting even
        # when visible reports exist today.
        SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, first_visible_at=datetime.now(UTC)
        )
        response = self.client.get(self._url())
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["max_reports_per_day"] is None
        assert data["reports_generated_today"] == 0

    def test_daily_report_limit_reached_reflects_todays_visible_reports(self):
        self.config.max_reports_per_day = 1
        self.config.save(update_fields=["max_reports_per_day"])
        SignalReport.objects.create(
            team=self.team, status=SignalReport.Status.READY, first_visible_at=datetime.now(UTC)
        )
        response = self.client.get(self._url())
        data = response.json()
        assert response.status_code == status.HTTP_200_OK, data
        assert data["reports_generated_today"] == 1
        assert data["daily_report_limit_reached"] is True

    def test_partial_update_preserves_autostart_enabled(self):
        # A team that turned autostart off must not have it silently re-enabled when it later
        # edits an unrelated field.
        self.config.autostart_enabled = False
        self.config.save(update_fields=["autostart_enabled"])
        response = self.client.post(
            self._url(),
            data={"default_slack_notification_channel": "C123|#posthog-signals"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        self.config.refresh_from_db()
        assert self.config.autostart_enabled is False

    # Each case starts from the model default, so the POST is the only change on the row. Setting
    # the switch on that row also stores the P2 threshold.
    @parameterized.expand(
        [
            (
                "threshold",
                "default_autostart_priority",
                "P1",
                [("project PR threshold", "changed", "P4", "P1")],
            ),
            (
                "slack_threshold",
                "default_slack_notification_min_priority",
                "P2",
                [("team Slack minimum priority", "created", None, "P2")],
            ),
            (
                "pr_generation",
                "autostart_enabled",
                False,
                [("PR generation", "created", None, False), ("project PR threshold", "changed", "P4", "P2")],
            ),
            (
                "slack_channel",
                "default_slack_notification_channel",
                "C123|#posthog-signals",
                [("team Slack channel", "created", None, "C123|#posthog-signals")],
            ),
            (
                "base_branches",
                "autostart_base_branches",
                {"acme/web": "staging"},
                [("base branch overrides", "created", None, {"acme/web": "staging"})],
            ),
            ("pr_state", "default_open_pull_request_ready", True, [("PRs open as", "changed", False, True)]),
            ("anomaly_scoring", "anomaly_scoring_enabled", False, [("anomaly scoring", "changed", True, False)]),
            (
                "close_inactive_reports",
                "auto_close_inactive_reports_after_days",
                0,
                [("days until inactive reports close", "created", None, 0)],
            ),
        ]
    )
    def test_update_is_recorded_in_the_activity_log(self, _name, field, sent, changes):
        response = self.client.post(self._url(), data={field: sent}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()

        entries = self._activity()
        assert len(entries) == 1
        entry = entries[0]
        assert entry.activity == "updated"
        assert entry.item_id == str(self.config.id)
        assert entry.user == self.user
        assert entry.detail is not None
        assert entry.detail["changes"] == [
            {"type": "SignalTeamConfig", "action": action, "field": label, "before": before, "after": after}
            for label, action, before, after in changes
        ]

    def test_reading_config_does_not_record_activity(self):
        # The viewset materializes a missing row on read. That is bookkeeping, so it must not
        # show up as whoever opened the settings having changed something.
        self.config.delete()
        response = self.client.get(self._url())
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert SignalTeamConfig.objects.filter(team=self.team).exists()
        assert self._activity() == []

    def test_create_carrying_a_nondefault_value_is_recorded_in_the_activity_log(self):
        # Slack onboarding sets a channel via update_or_create for teams whose row was never
        # materialized, so the row is created with the channel already set. That first choice
        # must still be audited even though it arrives as a create rather than an update.
        self.config.delete()
        set_default_slack_notification_channel(self.team.pk, "C123|#posthog-signals", integration_id=None)

        entries = self._activity()
        assert len(entries) == 1
        assert entries[0].detail is not None
        assert entries[0].detail["changes"] == [
            {
                "type": "SignalTeamConfig",
                "action": "created",
                "field": "team Slack channel",
                "before": None,
                "after": "C123|#posthog-signals",
            }
        ]

    def test_resending_the_same_values_does_not_record_activity(self):
        self.client.post(self._url(), data={"default_autostart_priority": "P1"}, format="json")
        assert len(self._activity()) == 1

        response = self.client.post(self._url(), data={"default_autostart_priority": "P1"}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert len(self._activity()) == 1

    @parameterized.expand(
        [
            (
                "reachable_entries_are_normalized",
                [],
                ["Acme/Assets", "acme/assets", "acme/docs"],
                status.HTTP_200_OK,
                ["acme/assets", "acme/docs"],
            ),
            ("unreachable_entry_is_rejected", [], ["acme/assets", "other/secret"], status.HTTP_400_BAD_REQUEST, []),
            # A stored entry that lost access can still be removed, and kept, without a fresh check.
            ("stored_entry_skips_the_check", ["acme/gone"], ["acme/gone"], status.HTTP_200_OK, ["acme/gone"]),
            ("stored_entry_can_be_removed", ["acme/gone"], [], status.HTTP_200_OK, []),
        ]
    )
    def test_update_implementation_repositories_checks_new_entries_against_the_installation(
        self, _name: str, stored: list[str], sent: list[str], expected_status: int, expected: list[str]
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        self.config.implementation_repositories = stored
        self.config.save(update_fields=["implementation_repositories"])
        Integration.objects.create(team=self.team, kind="github", config={"account": {"name": "acme"}})

        with patch.object(
            GitHubIntegration,
            "list_all_cached_repositories",
            return_value=[{"full_name": "acme/assets"}, {"full_name": "acme/docs"}],
        ):
            response = self.client.post(self._url(), {"implementation_repositories": sent}, format="json")

        assert response.status_code == expected_status, response.content
        self.config.refresh_from_db()
        assert self.config.implementation_repositories == (
            expected if expected_status == status.HTTP_200_OK else stored
        )


class TestEffectiveAutostartPriority(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_row", None, "P2"),
            ("never_chose", SignalTeamConfig(autostart_enabled=None, default_autostart_priority="P4"), "P2"),
            (
                "threshold_without_switch",
                SignalTeamConfig(autostart_enabled=None, default_autostart_priority="P3"),
                "P3",
            ),
            ("switch_on_at_p4", SignalTeamConfig(autostart_enabled=True, default_autostart_priority="P4"), "P4"),
        ]
    )
    def test_threshold(self, _name: str, config: SignalTeamConfig | None, expected: str) -> None:
        assert effective_autostart_priority(config) == expected


class TestSignalTeamConfigSerializerValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("not_owner_slash_repo", ["assets"]),
            ("too_many_entries", [f"acme/repo{i}" for i in range(MAX_IMPLEMENTATION_REPOSITORIES + 1)]),
        ]
    )
    def test_implementation_repositories_rejects_malformed_input(self, _name: str, value: list[str]) -> None:
        serializer = SignalTeamConfigSerializer(data={"implementation_repositories": value}, partial=True)
        assert not serializer.is_valid()
        assert "implementation_repositories" in serializer.errors

    @parameterized.expand(
        [
            ("off", 0, True),
            ("the_supported_window", 14, True),
            ("an_unsupported_window", 7, False),
            ("negative", -1, False),
            ("null", None, False),
        ]
    )
    def test_auto_close_inactive_reports_after_days_takes_off_or_a_supported_window(
        self, _name: str, value: int | None, accepted: bool
    ) -> None:
        serializer = SignalTeamConfigSerializer(data={"auto_close_inactive_reports_after_days": value}, partial=True)

        assert serializer.is_valid() is accepted, serializer.errors

    @parameterized.expand(list(STEERING_FIELDS.values()))
    def test_steering_rejects_oversized_instructions(self, field: str) -> None:
        serializer = SignalTeamConfigSerializer(data={field: "x" * AGENT_STEERING_MAX_LENGTH}, partial=True)
        assert serializer.is_valid(), serializer.errors
        serializer = SignalTeamConfigSerializer(data={field: "x" * (AGENT_STEERING_MAX_LENGTH + 1)}, partial=True)
        assert not serializer.is_valid()
        assert field in serializer.errors

    # No DB needed: these are field-level rejections that short-circuit in to_internal_value.
    # The endpoint wiring guard lives in TestSignalTeamConfigAPI.
    @parameterized.expand(
        [
            (
                "too_many_entries",
                {f"acme/repo{i}": "staging" for i in range(MAX_AUTOSTART_BASE_BRANCH_ENTRIES + 1)},
            ),
            ("oversized_repo_key", {"acme/" + "r" * 300: "staging"}),
        ]
    )
    def test_autostart_base_branches_rejects_oversized_input(self, _name, value):
        # Both cap the stored map and its full-copy activity-log row; without the bound a caller
        # with write access could append arbitrarily large rows by re-saving a huge map.
        serializer = SignalTeamConfigSerializer(data={"autostart_base_branches": value}, partial=True)
        assert not serializer.is_valid()
        assert "autostart_base_branches" in serializer.errors

    @parameterized.expand([("blank", ""), ("whitespace", "   "), ("null", None)])
    def test_pull_request_label_normalizes_an_empty_name_to_null(self, _name, value):
        # One stored shape for "use the default", so a team that clears the box does not save a
        # name GitHub would refuse.
        serializer = SignalTeamConfigSerializer(data={"pull_request_label": value}, partial=True)
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["pull_request_label"] is None

    def test_pull_request_label_rejects_a_name_github_would_refuse(self):
        serializer = SignalTeamConfigSerializer(data={"pull_request_label": "l" * 51}, partial=True)
        assert not serializer.is_valid()
        assert "pull_request_label" in serializer.errors
