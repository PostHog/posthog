from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import serializers, status
from slack_sdk.errors import SlackApiError

from posthog.models.integration import Integration
from posthog.models.team.team import Team
from posthog.models.user_integration import UserIntegration

from products.signals.backend.models import SignalTeamConfig, SignalUserAutonomyConfig
from products.signals.backend.slack_notification_targets import (
    is_slack_member_target,
    lookup_slack_user_id_by_email,
    saved_notification_integration,
    validate_slack_notification_target,
)


class TestSlackNotificationTargets(SimpleTestCase):
    def setUp(self) -> None:
        cache.clear()

    @parameterized.expand(
        [
            ("member id", "U0123ABC456", True),
            ("member id with display name", "U0123ABC456|@sam", True),
            ("enterprise grid member", "W0123ABC456|@sam", True),
            ("public channel", "C0123ABC456|#alerts", False),
            ("private channel", "G0123ABC456|#alerts", False),
            # A `D` id is Slack's own DM conversation, delivered as a plain channel target.
            ("dm conversation", "D0123ABC456", False),
            ("free text", "not-a-target", False),
        ]
    )
    def test_is_slack_member_target(self, _name: str, target: str, expected: bool) -> None:
        assert is_slack_member_target(target) is expected

    def test_channel_target_is_not_resolved_against_slack(self) -> None:
        with patch("products.signals.backend.slack_notification_targets.SlackIntegration") as slack_cls:
            validate_slack_notification_target(MagicMock(), "C0123ABC456|#alerts", None)
        assert slack_cls.call_count == 0

    def test_member_target_without_a_workspace_is_rejected(self) -> None:
        with self.assertRaises(serializers.ValidationError):
            validate_slack_notification_target(MagicMock(), "U0123ABC456|@sam", None)

    def test_email_lookup_reuses_the_cached_result(self) -> None:
        integration = MagicMock(id=321)
        slack = MagicMock(integration=integration)
        slack.client.users_lookupByEmail.return_value = {"ok": True, "user": {"id": "U0123ABC456"}}

        assert lookup_slack_user_id_by_email(slack, "sam@example.com") == "U0123ABC456"
        assert lookup_slack_user_id_by_email(slack, "sam@example.com") == "U0123ABC456"
        slack.client.users_lookupByEmail.assert_called_once_with(email="sam@example.com")

    def test_email_lookup_stops_when_the_workspace_budget_is_spent(self) -> None:
        integration = MagicMock(id=654)
        slack = MagicMock(integration=integration)
        cache.set("signals/slack/654/member_lookup_budget", 30, 60)

        with self.assertRaises(serializers.ValidationError):
            lookup_slack_user_id_by_email(slack, "sam@example.com")
        slack.client.users_lookupByEmail.assert_not_called()


class TestSlackNotificationTargetAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"team": {"id": "T123"}},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=self.user,
        )

    def _url(self) -> str:
        return "/api/users/@me/signal_autonomy/"

    def _post(self, payload: dict, *, member: dict | None, email_member_id: str | None = None):
        """POST the payload with a Slack workspace that knows `member` and nobody else."""
        with patch("products.signals.backend.slack_notification_targets.SlackIntegration") as slack_cls:
            slack = slack_cls.return_value
            slack.get_user_by_id.side_effect = lambda member_id: (
                member if member and member_id == member["id"] else None
            )
            slack.client.users_lookupByEmail.return_value = {
                "ok": bool(email_member_id),
                "user": {"id": email_member_id},
            }
            response = self.client.post(
                self._url(), {"slack_notification_integration_id": self.integration.id, **payload}
            )
            return response, slack

    def _saved_target(self) -> str | None:
        config = SignalUserAutonomyConfig.objects.filter(user=self.user).first()
        return config.slack_notification_channel if config else None

    def test_direct_message_resolves_the_callers_own_slack_account_by_email(self):
        response, _ = self._post(
            {"slack_notification_direct_message": True},
            member={"id": "U0123ABC456", "profile": {"display_name": "sam"}},
            email_member_id="U0123ABC456",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._saved_target() == "U0123ABC456|@sam"

    def test_direct_message_prefers_the_slack_account_linked_to_posthog(self):
        # The linked account wins over an email match, which misses when the two emails differ.
        UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.SLACK,
            integration_id="U0456DEF789",
            config={"slack_team_id": "T123"},
        )

        response, slack = self._post(
            {"slack_notification_direct_message": True},
            member={"id": "U0456DEF789", "profile": {"display_name": "kai"}},
            email_member_id="U0123ABC456",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._saved_target() == "U0456DEF789|@kai"
        slack.client.users_lookupByEmail.assert_not_called()

    def test_direct_message_is_refused_when_the_workspace_has_no_account_for_the_caller(self):
        # Saving anyway would leave a setting that never delivers, which reads as "notifications on".
        response, _ = self._post({"slack_notification_direct_message": True}, member=None)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert self._saved_target() is None

    def test_member_target_the_workspace_cannot_dm_is_refused(self):
        # `get_user_by_id` refuses bots, deactivated accounts, guests, and outside members.
        response, _ = self._post({"slack_notification_channel": "U0123ABC456|@sam"}, member=None)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert self._saved_target() is None

    def test_member_target_must_match_the_callers_own_slack_account(self):
        response, _ = self._post(
            {"slack_notification_channel": "U0999OTHER|@other"},
            member={"id": "U0123ABC456", "profile": {"display_name": "sam"}},
            email_member_id="U0123ABC456",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert self._saved_target() is None

    def test_member_target_can_match_the_callers_own_slack_account(self):
        response, _ = self._post(
            {"slack_notification_channel": "U0123ABC456|@sam"},
            member={"id": "U0123ABC456", "profile": {"display_name": "sam"}},
            email_member_id="U0123ABC456",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._saved_target() == "U0123ABC456|@sam"

    def test_workspace_change_resolves_a_saved_direct_message_again(self):
        SignalUserAutonomyConfig.objects.create(
            user=self.user,
            slack_notification_integration=self.integration,
            slack_notification_channel="U0123OLD456|@sam",
        )
        next_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T456",
            config={"team": {"id": "T456"}},
            sensitive_config={"access_token": "xoxb-next"},
            created_by=self.user,
        )

        response, _ = self._post(
            {"slack_notification_integration_id": next_integration.id},
            member={"id": "U0456NEW789", "profile": {"display_name": "sam"}},
            email_member_id="U0456NEW789",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._saved_target() == "U0456NEW789|@sam"

    def test_missing_member_scope_returns_reconnect_guidance(self):
        with patch("products.signals.backend.slack_notification_targets.SlackIntegration") as slack_cls:
            slack_cls.return_value.client.users_lookupByEmail.side_effect = SlackApiError(
                "missing scope", {"error": "missing_scope"}
            )
            response = self.client.post(
                self._url(),
                {
                    "slack_notification_integration_id": self.integration.id,
                    "slack_notification_direct_message": True,
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert "Reconnect Slack" in str(body), body

    @parameterized.expand(
        [
            ("current_team", True, True),
            ("no_current_team", True, False),
            ("integration_of_another_team", False, True),
        ]
    )
    def test_saved_notification_integration_is_read_in_the_given_team(
        self, _name: str, own_team: bool, pass_team: bool
    ) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        integration = (
            self.integration
            if own_team
            else Integration.objects.create(team=other_team, kind="slack", integration_id="T999")
        )
        SignalUserAutonomyConfig.objects.create(user=self.user, slack_notification_integration=integration)

        found = saved_notification_integration(self.user, self.team.id if pass_team else None)

        assert (found.id if found else None) == (integration.id if own_team and pass_team else None)

    def test_automatic_direct_messages_opt_out_persists_through_post_and_delete(self) -> None:
        response = self.client.post(
            self._url(),
            {"autostart_priority": "P1", "slack_automatic_direct_messages": False},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["slack_automatic_direct_messages"] is False
        assert response.json()["autostart_priority"] == "P1"

        # Editing an unrelated field leaves the stored opt-out untouched.
        response = self.client.post(self._url(), {"autostart_priority": "P2"})
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["slack_automatic_direct_messages"] is False

        # DELETE clears personal overrides but keeps the stored opt-out so missing-row=on does not re-enable DMs.
        delete_response = self.client.delete(self._url())
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT
        config = SignalUserAutonomyConfig.objects.get(user=self.user)
        assert config.slack_automatic_direct_messages is False
        assert config.autostart_priority is None

        # Opting back in and deleting removes the row completely.
        self.client.post(self._url(), {"slack_automatic_direct_messages": True})
        assert self.client.delete(self._url()).status_code == status.HTTP_204_NO_CONTENT
        assert not SignalUserAutonomyConfig.objects.filter(user=self.user).exists()

    def test_team_config_returns_automatic_direct_messages_status(self) -> None:
        SignalTeamConfig.objects.create(
            team=self.team,
            default_slack_notification_channel="CTEAM|#posthog-inbox",
            default_slack_notification_integration_id=self.integration.id,
            onboarding={"slack_dm_variant": "test"},
        )
        config_url = f"/api/projects/{self.team.id}/signals/config/"

        before_sync = self.client.get(config_url)
        assert before_sync.status_code == status.HTTP_200_OK, before_sync.json()
        assert before_sync.json()["slack_automatic_direct_messages"] == {"enabled": True, "matched": None}

        with patch(
            "products.slack_app.backend.facade.api.weak_slack_member_link_status",
            return_value=True,
        ):
            after_match = self.client.get(config_url)
        assert after_match.json()["slack_automatic_direct_messages"] == {"enabled": True, "matched": True}

        with patch(
            "products.slack_app.backend.facade.api.weak_slack_member_link_status",
            return_value=False,
        ):
            after_miss = self.client.get(config_url)
        assert after_miss.json()["slack_automatic_direct_messages"] == {"enabled": True, "matched": False}
