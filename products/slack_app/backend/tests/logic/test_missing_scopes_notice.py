from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase

from parameterized import parameterized
from slack_sdk.errors import SlackApiError
from structlog.testing import capture_logs

from posthog.models.integration import Integration, SlackIntegration
from posthog.models.organization import OrganizationMembership

from products.slack_app.backend.logic.missing_scopes_notice import (
    notify_missing_scopes,
    queue_missing_scopes_admin_notice,
)
from products.slack_app.backend.models import SlackUserProfileCache

MENTION = {"type": "app_mention", "channel": "C001", "user": "U123", "ts": "1234.5678", "text": "hi"}
MISSING = frozenset({"channels:history"})
PERMALINK = "https://example.slack.com/archives/C001/p12345678"


class TestNotifyMissingScopes(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def _slack(self, history: list[dict], refusing: set[str]) -> tuple[MagicMock, list[tuple[str, str, str | None]]]:
        delivered: list[tuple[str, str, str | None]] = []

        def post_message(*, channel, text, thread_ts=None):
            if ("dm" if channel == "U123" else "thread") in refusing:
                raise Exception("not_in_channel")
            delivered.append(("message", channel, thread_ts))
            return {"ok": True}

        def post_ephemeral(*, channel, user, text, thread_ts=None):
            if "ephemeral" in refusing:
                raise Exception("not_in_channel")
            delivered.append(("ephemeral", channel, thread_ts))

        slack = MagicMock()
        slack.integration = MagicMock(id=1, team_id=2)
        slack.client.conversations_history.return_value = {"messages": history}
        slack.client.chat_postMessage.side_effect = post_message
        slack.client.chat_postEphemeral.side_effect = post_ephemeral
        return slack, delivered

    @parameterized.expand(
        [
            # Slack can leave a top-level mention posted a moment ago out of conversations.history,
            # which skips the thread reply as if the mention had been deleted.
            ("mention_not_in_history", {}, [], set(), "ephemeral", [("ephemeral", "C001", None)]),
            # A thread root carries `thread_ts` equal to its own `ts` and is still a top-level post.
            (
                "thread_root_not_in_history",
                {"thread_ts": "1234.5678"},
                [],
                set(),
                "ephemeral",
                [("ephemeral", "C001", None)],
            ),
            (
                "channel_refuses_posts",
                {},
                [{"ts": "1234.5678"}],
                {"thread", "ephemeral"},
                "dm",
                [("message", "U123", None)],
            ),
            ("no_surface_works", {}, [{"ts": "1234.5678"}], {"thread", "ephemeral", "dm"}, None, []),
        ]
    )
    def test_top_level_mention_notice_reaches_a_surface_that_takes_it(
        self, _name, event_fields, history, refusing, expected_surface, expected_delivered
    ):
        slack, delivered = self._slack(history, refusing)

        with capture_logs() as logs:
            surface = notify_missing_scopes(slack, {**MENTION, **event_fields}, frozenset({"channels:history"}))

        assert surface == expected_surface
        assert delivered == expected_delivered
        undelivered = any(log["event"] == "slack_app_missing_scopes_notice_undelivered" for log in logs)
        assert undelivered is (expected_surface is None)

    @parameterized.expand(
        [
            ("first_delivered", set(), "throttled", [("message", "C001", "1234.5678")]),
            # A notice that reached nobody leaves the interval unused, so the next mention tries again.
            ("first_undelivered", {"thread", "ephemeral", "dm"}, None, []),
        ]
    )
    def test_second_mention_in_the_interval_gets_the_notice_only_if_the_first_missed(
        self, _name, refusing, expected_second, expected_delivered
    ):
        slack, delivered = self._slack([{"ts": "1234.5678"}], refusing)
        missing = frozenset({"channels:history"})

        notify_missing_scopes(slack, MENTION, missing)
        second = notify_missing_scopes(slack, {**MENTION, "ts": "1234.9999"}, missing)

        assert second == expected_second
        assert delivered == expected_delivered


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
        self.current_roles: dict[str, str] = {}
        self.slack_client.users_info.side_effect = self._users_info
        self.enterContext(patch("posthog.models.integration.slack.WebClient", return_value=self.slack_client))

    def _users_info(self, *, user):
        role = self.current_roles.get(user, "member")
        return {
            "ok": True,
            "user": {"id": user, "is_owner": role == "owner", "is_admin": role in ("owner", "admin")},
        }

    def _post_message(self, *, channel, text):
        if self.post_error is not None:
            raise self.post_error
        self.posted.append((channel, text))
        return {"ok": True}

    def _creator_in_slack(self, slack_user_id: str | None, *, first_error: Exception | None = None) -> None:
        if slack_user_id is None:
            answer: Exception | dict = SlackApiError(
                message="users_not_found", response={"ok": False, "error": "users_not_found"}
            )
        else:
            answer = {"ok": True, "user": {"id": slack_user_id, "profile": {"email": self.user.email}}}
        pending_errors = [first_error] if first_error else []

        def lookup_by_email(**_kwargs):
            if pending_errors:
                raise pending_errors.pop()
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.slack_client.users_lookupByEmail.side_effect = lookup_by_email

    def _cache_profile(self, slack_user_id: str, cached_role: str, current_role: str) -> None:
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id=slack_user_id,
            email=f"{slack_user_id.lower()}@example.com",
            is_owner=cached_role == "owner",
            is_admin=cached_role in ("owner", "admin"),
        )
        self.current_roles[slack_user_id] = current_role

    @parameterized.expand(
        [
            ("connected_by_user_in_slack", "U_CREATOR", None, True, [], "U_CREATOR"),
            (
                "workspace_owner_before_admin",
                None,
                None,
                True,
                [("U_ADMIN", "admin", "admin"), ("U_OWNER", "owner", "owner")],
                "U_OWNER",
            ),
            (
                "creator_lookup_times_out",
                "U_CREATOR",
                TimeoutError("timed out"),
                True,
                [("U_OWNER", "owner", "owner")],
                "U_OWNER",
            ),
            ("creator_left_the_organization", "U_CREATOR", None, False, [("U_OWNER", "owner", "owner")], "U_OWNER"),
            (
                "cached_owner_since_demoted",
                None,
                None,
                True,
                [("U_OWNER", "owner", "member"), ("U_ADMIN", "admin", "admin")],
                "U_ADMIN",
            ),
            ("admin_is_the_mentioner", "U123", None, True, [], None),
            ("nobody_to_tell", None, None, True, [], None),
        ]
    )
    def test_direct_message_goes_to_a_person_who_can_reconnect(
        self, _name, creator_slack_user_id, lookup_error, creator_in_organization, profiles, expected_recipient
    ):
        self._creator_in_slack(creator_slack_user_id, first_error=lookup_error)
        if not creator_in_organization:
            OrganizationMembership.objects.filter(organization=self.organization, user=self.user).delete()
        for slack_user_id, cached_role, current_role in profiles:
            self._cache_profile(slack_user_id, cached_role, current_role)

        queue_missing_scopes_admin_notice(SlackIntegration(self.integration), MENTION, MISSING)

        assert [channel for channel, _ in self.posted] == ([expected_recipient] if expected_recipient else [])
        if expected_recipient:
            text = self.posted[0][1]
            assert "<@U123>" in text and "<#C001>" in text and "`channels:history`" in text
            assert PERMALINK in text

    @parameterized.expand(
        [
            ("first_delivered", None, None, False, 1),
            ("first_post_failed", Exception("channel_not_found"), None, True, 1),
            ("first_lookup_timed_out", None, TimeoutError("timed out"), True, 1),
        ]
    )
    def test_admin_gets_one_message_per_interval(
        self, _name, first_post_error, first_lookup_error, expected_second_queued, expected_posts
    ):
        self._creator_in_slack("U_CREATOR", first_error=first_lookup_error)
        slack = SlackIntegration(self.integration)

        self.post_error = first_post_error
        # Tasks run eagerly here, and an exception would reach the dispatch, which releases the
        # interval itself. In production it stays in the worker, so the task must not raise.
        first_queued = queue_missing_scopes_admin_notice(slack, MENTION, MISSING)
        self.post_error = None
        second_queued = queue_missing_scopes_admin_notice(slack, {**MENTION, "ts": "1234.9999"}, MISSING)

        assert first_queued is True
        assert second_queued is expected_second_queued
        assert len(self.posted) == expected_posts
