from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache

from parameterized import parameterized
from slack_sdk.errors import SlackApiError

from posthog.models.integration import Integration, SlackIntegration

from products.slack_app.backend.api import _queue_missing_scopes_admin_notice
from products.slack_app.backend.models import SlackUserProfileCache

MENTION = {"type": "app_mention", "channel": "C001", "user": "U123", "ts": "1234.5678", "text": "hi"}
MISSING = frozenset({"channels:history"})
PERMALINK = "https://example.slack.com/archives/C001/p12345678"


class TestMissingScopesAdminNotice(BaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            config={"scope": "chat:write"},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=self.user,
        )
        self.posted: list[tuple[str, str]] = []
        self.slack_client = MagicMock()
        self.slack_client.chat_getPermalink.return_value = {"ok": True, "permalink": PERMALINK}
        self.slack_client.chat_postMessage.side_effect = self._post_message
        self.post_error: Exception | None = None
        self.enterContext(patch("posthog.models.integration.slack.WebClient", return_value=self.slack_client))

    def _post_message(self, *, channel, text):
        if self.post_error is not None:
            raise self.post_error
        self.posted.append((channel, text))
        return {"ok": True}

    def _creator_in_slack(self, slack_user_id: str | None) -> None:
        if slack_user_id is None:
            self.slack_client.users_lookupByEmail.side_effect = SlackApiError(
                message="users_not_found", response={"ok": False, "error": "users_not_found"}
            )
        else:
            self.slack_client.users_lookupByEmail.return_value = {
                "ok": True,
                "user": {"id": slack_user_id, "profile": {"email": self.user.email}},
            }

    def _cache_profile(self, slack_user_id: str, *, is_owner: bool = False, is_admin: bool = False) -> None:
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id=slack_user_id,
            email=f"{slack_user_id.lower()}@example.com",
            is_owner=is_owner,
            is_admin=is_admin,
        )

    @parameterized.expand(
        [
            ("connected_by_user_in_slack", "U_CREATOR", [], "U_CREATOR"),
            ("workspace_owner_before_admin", None, [("U_ADMIN", False, True), ("U_OWNER", True, False)], "U_OWNER"),
            ("admin_is_the_mentioner", "U123", [], None),
            ("nobody_to_tell", None, [], None),
        ]
    )
    def test_direct_message_goes_to_a_person_who_can_reconnect(
        self, _name, creator_slack_user_id, profiles, expected_recipient
    ):
        self._creator_in_slack(creator_slack_user_id)
        for slack_user_id, is_owner, is_admin in profiles:
            self._cache_profile(slack_user_id, is_owner=is_owner, is_admin=is_admin)

        _queue_missing_scopes_admin_notice(SlackIntegration(self.integration), MENTION, MISSING)

        assert [channel for channel, _ in self.posted] == ([expected_recipient] if expected_recipient else [])
        if expected_recipient:
            text = self.posted[0][1]
            assert "<@U123>" in text and "<#C001>" in text and "`channels:history`" in text
            assert PERMALINK in text

    @parameterized.expand(
        [
            ("first_delivered", None, False, 1),
            # A failed post releases the interval, so the next unanswered mention tries again.
            ("first_failed", Exception("channel_not_found"), True, 1),
        ]
    )
    def test_admin_gets_one_message_per_interval(self, _name, first_error, expected_second_queued, expected_posts):
        self._creator_in_slack("U_CREATOR")
        slack = SlackIntegration(self.integration)

        self.post_error = first_error
        _queue_missing_scopes_admin_notice(slack, MENTION, MISSING)
        self.post_error = None
        second_queued = _queue_missing_scopes_admin_notice(slack, {**MENTION, "ts": "1234.9999"}, MISSING)

        assert second_queued is expected_second_queued
        assert len(self.posted) == expected_posts
