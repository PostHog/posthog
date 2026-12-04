from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.test.client import RequestFactory

from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.api import (
    ROUTE_HANDLED_LOCALLY,
    ROUTE_NO_INTEGRATION,
    _channel_onboarding_cache_key,
    _team_join_onboarding_cache_key,
    route_posthog_code_event_to_relevant_region,
)
from products.slack_app.backend.models import SlackChannel, SlackSettings
from products.slack_app.backend.services.slack_auth import get_cached_auth_state, write_auth_state_ok
from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES

MEMBER_EMAIL = "dev@example.com"


class _SlackRoutingTestBase(TestCase):
    """Shared workspace fixtures for the routing tests below: real Postgres
    rows for the org/team/membership/integration, with the side-effecting
    Slack API mocked per test."""

    SLACK_TEAM_ID = "T12345"

    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create(email=MEMBER_EMAIL, distinct_id="user-1")
        OrganizationMembership.objects.create(organization=self.organization, user=self.user)
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id=self.SLACK_TEAM_ID,
            config={"scope": ",".join(sorted(REQUIRED_SLACK_SCOPES))},
            sensitive_config={"access_token": "xoxb-test"},
        )
        # ``load_integrations`` now eagerly calls ``auth.test`` on cache miss.
        # These tests patch ``products.slack_app.backend.api.SlackIntegration``
        # but the resolver imports SlackIntegration from
        # ``posthog.models.integration`` directly, so the patch doesn't catch
        # the resolver's call. Pre-populate the cache with ``ok=true`` so the
        # resolver short-circuits; ``bot_user_id=None`` keeps
        # ``get_cached_bot_user_id`` falling through to the (mocked)
        # ``auth.test`` call the onboarding flow expects.
        write_auth_state_ok(self.integration.id, bot_user_id=None)

    def _request(self):
        return self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")


@override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
class TestMemberJoinedChannelRouting(_SlackRoutingTestBase):
    """Routing-level coverage for the channel onboarding flow."""

    BOT_USER_ID = "U_BOT"
    CHANNEL_ID = "C_NEW_CHANNEL"

    def _event(self, *, user: str | None = None, channel: str | None = None, inviter: str | None = None) -> dict:
        event = {
            "type": "member_joined_channel",
            "user": user if user is not None else self.BOT_USER_ID,
            "channel": channel if channel is not None else self.CHANNEL_ID,
            "channel_type": "C",
        }
        if inviter is not None:
            event["inviter"] = inviter
        return event

    def _mock_slack(self, slack_cls_mock, *, bot_user_id: str | None = BOT_USER_ID, post_ok: bool = True):
        instance = MagicMock()
        instance.client.auth_test.return_value = {"user_id": bot_user_id}
        if post_ok:
            instance.client.chat_postMessage.return_value = {"ok": True}
        else:
            instance.client.chat_postMessage.side_effect = RuntimeError("slack down")
        slack_cls_mock.return_value = instance
        return instance

    @patch("products.slack_app.backend.analytics.ph_background_capture")
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_bot_joined_posts_onboarding_and_claims_dedupe(self, slack_cls, capture_factory):
        instance = self._mock_slack(slack_cls)

        result = route_posthog_code_event_to_relevant_region(
            self._request(), self._event(inviter="U_INVITER"), self.SLACK_TEAM_ID
        )

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_called_once()
        call_kwargs = instance.client.chat_postMessage.call_args.kwargs
        assert call_kwargs["channel"] == self.CHANNEL_ID
        assert any(block.get("type") == "actions" for block in call_kwargs["blocks"])
        # Dedupe slot is held so a Slack retry won't double-post.
        assert cache.get(_channel_onboarding_cache_key(self.SLACK_TEAM_ID, self.CHANNEL_ID)) is True
        captured = capture_factory.return_value.call_args.kwargs
        assert captured["event"] == "slack app bot joined channel"
        assert captured["properties"]["channel_id"] == self.CHANNEL_ID
        assert captured["properties"]["slack_user_id"] == "U_INVITER"

    @patch("products.slack_app.backend.tasks.refresh_slack_channel_metadata.delay")
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_bot_joining_a_channel_queues_its_description_refresh(self, slack_cls, refresh_delay):
        self._mock_slack(slack_cls)
        self.integration.config = {"scope": ",".join(sorted({*REQUIRED_SLACK_SCOPES, "channels:read"}))}
        self.integration.save()

        route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        refresh_delay.assert_called_once_with(
            team_id=self.team.id, integration_id=self.integration.id, slack_channel_id=self.CHANNEL_ID
        )

    @parameterized.expand(
        [
            ("channel", "channel", "U_INVITER", "public"),
            ("private_to_inviter", "inviter", "U_INVITER", "ephemeral"),
            # Without an inviter the private welcome has no reader, so nothing goes to the channel.
            ("private_without_inviter", "inviter", None, None),
            ("off", "off", "U_INVITER", None),
        ]
    )
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_welcome_mode_decides_who_sees_the_welcome(self, _name, mode, inviter, expected, slack_cls):
        instance = self._mock_slack(slack_cls)
        SlackSettings.objects.create(
            slack_workspace_id=self.SLACK_TEAM_ID, slack_user_id=None, channel_welcome_mode=mode
        )

        route_posthog_code_event_to_relevant_region(self._request(), self._event(inviter=inviter), self.SLACK_TEAM_ID)

        assert instance.client.chat_postMessage.called == (expected == "public")
        assert instance.client.chat_postEphemeral.called == (expected == "ephemeral")
        if expected == "ephemeral":
            call_kwargs = instance.client.chat_postEphemeral.call_args.kwargs
            assert (call_kwargs["channel"], call_kwargs["user"]) == (self.CHANNEL_ID, "U_INVITER")

    @patch("products.slack_app.backend.analytics.ph_background_capture")
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_human_joined_does_not_post(self, slack_cls, capture_factory):
        instance = self._mock_slack(slack_cls)

        result = route_posthog_code_event_to_relevant_region(
            self._request(), self._event(user="U_HUMAN"), self.SLACK_TEAM_ID
        )

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_not_called()
        assert cache.get(_channel_onboarding_cache_key(self.SLACK_TEAM_ID, self.CHANNEL_ID)) is None
        capture_factory.return_value.assert_not_called()

    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_duplicate_delivery_is_idempotent(self, slack_cls):
        instance = self._mock_slack(slack_cls)

        route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)
        route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        instance.client.chat_postMessage.assert_called_once()

    @patch("products.slack_app.backend.analytics.ph_background_capture")
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_ext_shared_channel_counts_the_join_without_a_welcome(self, slack_cls, capture_factory):
        instance = self._mock_slack(slack_cls)

        result = route_posthog_code_event_to_relevant_region(
            self._request(), self._event(), self.SLACK_TEAM_ID, is_ext_shared_channel=True
        )

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_not_called()
        instance.client.chat_postEphemeral.assert_not_called()
        assert cache.get(_channel_onboarding_cache_key(self.SLACK_TEAM_ID, self.CHANNEL_ID)) is None
        captured = capture_factory.return_value.call_args.kwargs
        assert captured["event"] == "slack app bot joined channel"
        assert captured["properties"]["is_ext_shared_channel"] is True

    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_auth_test_failure_drops_silently(self, slack_cls):
        instance = MagicMock()
        instance.client.auth_test.side_effect = RuntimeError("auth down")
        slack_cls.return_value = instance

        result = route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_not_called()

    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_post_failure_releases_dedupe_slot(self, slack_cls):
        self._mock_slack(slack_cls, post_ok=False)

        result = route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_HANDLED_LOCALLY
        # Slot released so a future retry can try again.
        assert cache.get(_channel_onboarding_cache_key(self.SLACK_TEAM_ID, self.CHANNEL_ID)) is None

    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_no_workspace_integration_routes_no_integration(self, slack_cls):
        self.integration.delete()
        # Mark the request as already-proxied so the dispatcher drops instead
        # of trying to forward to the other region (which would hit the network).
        request = self.factory.post(
            "/slack/event-callback/",
            HTTP_HOST="us.posthog.com",
            headers={"X-PostHog-Region-Proxied": "1"},
        )

        result = route_posthog_code_event_to_relevant_region(request, self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_NO_INTEGRATION
        slack_cls.assert_not_called()

    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_bot_user_id_is_cached(self, slack_cls):
        instance = self._mock_slack(slack_cls)

        route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)
        # Second event in a different channel; auth.test should only have been
        # called once because the bot user id is cached per integration.
        route_posthog_code_event_to_relevant_region(self._request(), self._event(channel="C_OTHER"), self.SLACK_TEAM_ID)

        assert instance.client.auth_test.call_count == 1
        cached_state = get_cached_auth_state(self.integration.id)
        assert cached_state is not None
        assert cached_state.ok is True
        assert cached_state.bot_user_id == self.BOT_USER_ID


@override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
class TestTeamJoinRouting(_SlackRoutingTestBase):
    """Routing-level coverage for the new-workspace-member welcome DM, with
    the assistant feature flag patched at the ``api`` import site."""

    JOINER_ID = "U_NEW"

    def _event(self, **user_flags) -> dict:
        return {"type": "team_join", "user": {"id": self.JOINER_ID, **user_flags}}

    def _mock_slack(self, slack_cls_mock, *, post_ok: bool = True):
        instance = MagicMock()
        if not post_ok:
            instance.client.chat_postMessage.side_effect = RuntimeError("slack down")
        slack_cls_mock.return_value = instance
        return instance

    @patch("products.slack_app.backend.api.is_slack_app_assistant_enabled", return_value=True)
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_org_member_join_sends_dm_and_claims_dedupe(self, slack_cls, _flag):
        instance = self._mock_slack(slack_cls)

        result = route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_called_once()
        assert instance.client.chat_postMessage.call_args.kwargs["channel"] == self.JOINER_ID
        assert cache.get(_team_join_onboarding_cache_key(self.SLACK_TEAM_ID, self.JOINER_ID)) is True

    @patch("products.slack_app.backend.api.request_onboarding")
    @patch("products.slack_app.backend.api.is_slack_app_onboarding_enabled", return_value=True)
    @patch("products.slack_app.backend.api.is_slack_app_assistant_enabled", return_value=True)
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_with_onboarding_on_a_new_member_gets_the_onboarding_thread_instead(
        self, slack_cls, _flag, _onboarding_flag, start_onboarding
    ):
        instance = self._mock_slack(slack_cls)

        result = route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_not_called()
        assert start_onboarding.call_args.args[1] == self.JOINER_ID
        assert start_onboarding.call_args.kwargs == {"may_start": True, "spread_burst": True}

    @parameterized.expand(
        [
            ("bot", {"is_bot": True}),
            ("restricted_guest", {"is_restricted": True}),
            ("ultra_restricted_guest", {"is_ultra_restricted": True}),
        ]
    )
    @patch("products.slack_app.backend.api.is_slack_app_assistant_enabled", return_value=True)
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_non_full_members_are_ignored(self, _name, user_flags, slack_cls, _flag):
        result = route_posthog_code_event_to_relevant_region(
            self._request(), self._event(**user_flags), self.SLACK_TEAM_ID
        )

        assert result == ROUTE_HANDLED_LOCALLY
        slack_cls.assert_not_called()
        assert cache.get(_team_join_onboarding_cache_key(self.SLACK_TEAM_ID, self.JOINER_ID)) is None

    @patch("products.slack_app.backend.api.is_slack_app_assistant_enabled", return_value=False)
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_assistant_flag_off_gets_no_dm(self, slack_cls, _flag):
        instance = self._mock_slack(slack_cls)

        result = route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_HANDLED_LOCALLY
        instance.client.chat_postMessage.assert_not_called()

    @patch("products.slack_app.backend.api.is_slack_app_assistant_enabled", return_value=True)
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_duplicate_delivery_is_idempotent(self, slack_cls, _flag):
        instance = self._mock_slack(slack_cls)

        route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)
        route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        instance.client.chat_postMessage.assert_called_once()

    @patch("products.slack_app.backend.api.is_slack_app_assistant_enabled", return_value=True)
    @patch("products.slack_app.backend.api.SlackIntegration")
    def test_post_failure_releases_dedupe_slot(self, slack_cls, _flag):
        self._mock_slack(slack_cls, post_ok=False)

        result = route_posthog_code_event_to_relevant_region(self._request(), self._event(), self.SLACK_TEAM_ID)

        assert result == ROUTE_HANDLED_LOCALLY
        assert cache.get(_team_join_onboarding_cache_key(self.SLACK_TEAM_ID, self.JOINER_ID)) is None


@override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
class TestChannelLifecycleRouting(_SlackRoutingTestBase):
    @parameterized.expand([("channel_deleted",), ("channel_shared",)])
    def test_a_deleted_or_shared_channel_loses_its_description(self, event_type):
        SlackChannel.objects.create(slack_workspace_id=self.SLACK_TEAM_ID, slack_channel_id="C01", topic="Replays")

        result = route_posthog_code_event_to_relevant_region(
            self._request(), {"type": event_type, "channel": "C01", "user": "U01"}, self.SLACK_TEAM_ID
        )

        assert result == ROUTE_HANDLED_LOCALLY
        assert SlackChannel.objects.get(slack_channel_id="C01").topic == ""

    @patch("products.slack_app.backend.api.cross_region_routing_enabled", return_value=True)
    @patch("products.slack_app.backend.api._proxy_event_to_region")
    def test_a_gone_channel_is_forgotten_in_both_regions(self, proxy, _cross_region):
        SlackChannel.objects.create(slack_workspace_id=self.SLACK_TEAM_ID, slack_channel_id="C01", topic="Replays")

        route_posthog_code_event_to_relevant_region(
            self._request(), {"type": "channel_deleted", "channel": "C01"}, self.SLACK_TEAM_ID
        )

        assert SlackChannel.objects.get(slack_channel_id="C01").topic == ""
        assert proxy.call_args.args[1] == "eu.posthog.com"
