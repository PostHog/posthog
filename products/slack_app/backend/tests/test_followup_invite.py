from unittest.mock import patch

from django.test import TestCase

from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.models.organization import Organization
from posthog.models.team import Team

from products.slack_app.backend.facade.api import slack_alert_followup_invite
from products.slack_app.backend.services.followup_invite import build_followup_invite
from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES, bot_is_ready


class TestBotIsReady(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=self.org, name="Team")

    def _integration(self, scopes: frozenset[str]) -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T1",
            config={"scope": ",".join(sorted(scopes))},
            sensitive_config={"access_token": "xoxb-test"},
        )

    @parameterized.expand(
        [
            ("full_scopes", REQUIRED_SLACK_SCOPES, True),
            ("missing_scopes", frozenset({"chat:write"}), False),
        ]
    )
    def test_bot_is_ready(self, _name: str, scopes: frozenset[str], expected: bool) -> None:
        assert bot_is_ready(self._integration(scopes)) is expected


class TestBuildExploreHint(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=self.org, name="Team")

    def _integration(self, scopes: frozenset[str]) -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T1",
            config={"scope": ",".join(sorted(scopes))},
            sensitive_config={"access_token": "xoxb-test"},
        )

    def test_no_integration_returns_none(self) -> None:
        assert build_followup_invite(None, utm_tags="utm", ai_enabled=True) is None

    def test_ai_disabled_returns_none(self) -> None:
        # Org hasn't approved AI data processing — don't nudge toward the AI bot, even with a ready install.
        assert build_followup_invite(self._integration(REQUIRED_SLACK_SCOPES), utm_tags="utm", ai_enabled=False) is None

    def test_bot_ready_nudges_mention(self) -> None:
        hint = build_followup_invite(self._integration(REQUIRED_SLACK_SCOPES), utm_tags="utm", ai_enabled=True)
        assert hint is not None
        assert hint["type"] == "context"
        assert "@PostHog" in hint["elements"][0]["text"]

    def test_bot_not_ready_links_docs(self) -> None:
        hint = build_followup_invite(self._integration(frozenset({"chat:write"})), utm_tags="utm", ai_enabled=True)
        assert hint is not None
        text = hint["elements"][0]["text"]
        assert "docs/slack-app?utm" in text
        assert "Reply in this thread" not in text


class TestSlackAlertFollowupInvite(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=self.org, name="Team")

    @parameterized.expand(
        [
            ("ready_install_with_flag", REQUIRED_SLACK_SCOPES, True, True, True),
            ("flag_off", REQUIRED_SLACK_SCOPES, False, True, False),
            # A legacy install gets nothing, not the setup link the other surfaces fall back to.
            ("install_cannot_be_mentioned", frozenset({"chat:write", "links:read"}), True, True, False),
            ("ai_not_approved", REQUIRED_SLACK_SCOPES, True, False, False),
        ]
    )
    def test_invite_shown_only_to_a_mentionable_install_with_the_flag(
        self, _name: str, scopes: frozenset[str], flag_on: bool, ai_approved: bool, expected: bool
    ) -> None:
        self.org.is_ai_data_processing_approved = ai_approved
        self.org.save()
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T1",
            config={"scope": ",".join(sorted(scopes))},
            sensitive_config={"access_token": "xoxb-test"},
        )

        with patch("products.slack_app.backend.feature_flags.posthoganalytics.feature_enabled", return_value=flag_on):
            invite = slack_alert_followup_invite(integration)

        if not expected:
            assert invite is None
            return
        assert invite == {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "💬 Reply in this thread and mention *@PostHog* with a question to dig into this alert.",
                }
            ],
        }
