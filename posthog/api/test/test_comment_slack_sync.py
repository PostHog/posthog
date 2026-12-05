from datetime import timedelta
from uuid import UUID

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from celery.exceptions import Retry
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import Throttled
from slack_sdk.errors import SlackApiError

from posthog.api.comments import _slack_thread_url
from posthog.helpers.slack_thread_mirror import _discussion_card_blocks
from posthog.models import Organization, OrganizationMembership, Team
from posthog.models.comment import Comment, CommentSlackThread
from posthog.models.comment.comment import OBSERVATION_COMMENT_SCOPES
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal
from posthog.tasks.comment_slack_sync import (
    BACKFILL_BATCH_SIZE,
    BACKFILL_RESCHEDULE_COUNTDOWN_SECONDS,
    LINKED_THREAD_IMPORT_MESSAGE_LIMIT,
    SLACK_SYNCED_TS_KEY,
    _save_slack_reply_once,
    _stamp_import_state,
    backfill_comment_slack_thread,
    import_linked_slack_thread,
    ingest_slack_discussion_reply,
    mirror_comment_reply_to_slack,
)

from products.access_control.backend.models.access_control import AccessControl
from products.canvas.backend.facade import testing as canvas_testing
from products.conversations.backend.models import TeamConversationsSlackConfig, Ticket
from products.conversations.backend.models.constants import Channel, Status


class TestDiscussionCardBlocks(SimpleTestCase):
    def _card_text(self, body: str) -> str:
        blocks = _discussion_card_blocks(
            body_mrkdwn=body, author_name="Ann", item_url="https://app.posthog.com/i/1", item_label="Insight"
        )
        return blocks[0]["text"]["text"]

    def test_every_line_of_a_multiline_body_stays_in_the_quote(self):
        # mrkdwn's ">" quotes one line, so without a prefix per line the tail of a comment
        # renders as the card's own text rather than as the quoted comment.
        text = self._card_text("first line\nsecond line\n\nfourth line")

        quoted = text.split("in PostHog:\n\n", 1)[1]
        assert quoted == "> first line\n> second line\n> \n> fourth line"

    def test_empty_body_still_renders_a_quoted_placeholder(self):
        assert self._card_text("").endswith("> _(no text)_")


class TestSendCommentToSlack(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"authed_user": {"id": "u"}},
            sensitive_config={"access_token": "xoxb-test"},
        )

    def _comment(self, **kwargs) -> Comment:
        defaults: dict = {
            "team": self.team,
            "scope": "Insight",
            "item_id": "42",
            "content": "hello",
            "created_by": self.user,
        }
        if kwargs.get("scope") == "Ticket":
            ticket = Ticket.objects.create_with_number(
                team=self.team,
                channel_source=Channel.WIDGET,
                widget_session_id="slack-send-session",
                distinct_id="slack-send-user",
                status=Status.OPEN,
            )
            defaults["item_id"] = str(ticket.id)
        defaults.update(kwargs)
        return Comment.objects.create(**defaults)

    @parameterized.expand(
        [
            # ts dot stripped, archives permalink form
            ("with_ts", "1700.1", "https://app.slack.com/archives/C1/p17001"),
            # not yet posted: link to the channel
            ("no_ts", "", "https://app.slack.com/archives/C1"),
        ]
    )
    def test_slack_thread_url(self, _name, ts, expected):
        thread = CommentSlackThread(slack_channel_id="C1", slack_thread_ts=ts, slack_team_id="T123")
        assert _slack_thread_url(thread) == expected

    def _send(self, comment_id, channel_id: str = "C1", integration_id: int | None = None, extra: dict | None = None):
        return self.client.post(
            f"/api/projects/{self.team.id}/comments/{comment_id}/send_to_slack/",
            {
                "integration_id": integration_id or self.integration.id,
                "channel_id": channel_id,
                **(extra or {}),
            },
        )

    def _mock_channel_info(self, mock_slack, name: str = "team-support", is_private: bool = False, **flags) -> None:
        mock_slack.return_value.client.conversations_info.return_value = {
            "channel": {"id": "C1", "name": name, "is_private": is_private, **flags}
        }

    @parameterized.expand(
        [
            # is_im conversations don't report is_private, so without an explicit guard a member
            # could mirror a discussion into someone's DMs with the bot.
            ("dm", "Insight", {"is_im": True}, "direct message"),
            ("group_dm", "Insight", {"is_mpim": True, "is_private": True}, "direct message"),
            ("ticket_to_shared_channel", "Ticket", {"is_ext_shared": True}, "shared with another workspace"),
        ]
    )
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_rejects_disallowed_channel_kinds(self, _name, scope, flags, expected_detail, mock_slack, _flag, _backfill):
        self._mock_channel_info(mock_slack, **flags)
        comment = self._comment(scope=scope)

        res = self._send(comment.id)

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_detail in str(res.json())
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()
        mock_slack.return_value.client.chat_postMessage.assert_not_called()

    @parameterized.expand(
        [
            ("insight", "Insight", {}),
            ("insight_to_shared_channel", "Insight", {"is_ext_shared": True}),
            ("ticket", "Ticket", {}),
        ]
    )
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_creates_mirror_posts_root_and_enqueues_backfill(
        self, _name, scope, flags, mock_slack, _flag, mock_backfill
    ):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.1"}
        self._mock_channel_info(mock_slack, **flags)
        comment = self._comment(scope=scope)

        # A client-supplied channel_name must have no effect — the name is resolved from Slack.
        res = self._send(comment.id, extra={"channel_name": "#spoofed"})

        assert res.status_code == status.HTTP_200_OK, res.json()
        mirror = CommentSlackThread.objects.for_team(self.team.id).get()
        assert mirror.source_comment_id == comment.id
        assert mirror.slack_thread_ts == "1700.1"
        assert (mirror.slack_channel_id, mirror.slack_team_id) == ("C1", "T123")
        assert mirror.slack_channel_name == "team-support"
        assert res.json()["slack_channel_name"] == "team-support"
        # Only the root is posted synchronously; replies are backfilled out-of-band.
        assert mock_slack.return_value.client.chat_postMessage.call_count == 1
        mock_backfill.assert_called_once_with(comment_slack_thread_id=str(mirror.id))

    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_a_token_with_comment_write_can_send_a_discussion(self, mock_slack, _flag, _backfill):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.1"}
        self._mock_channel_info(mock_slack)
        comment = self._comment()
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="agent", user=self.user, secure_value=hash_key_value(value), scopes=["comment:write"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {value}")

        res = self._send(comment.id)

        assert res.status_code == status.HTTP_200_OK, res.json()

    @patch("posthog.api.integration.SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE", 1)
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_idempotent_does_not_repost(self, mock_slack, _flag, _backfill):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.1"}
        self._mock_channel_info(mock_slack)
        comment = self._comment()

        first = self._send(comment.id)
        second = self._send(comment.id)

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_200_OK
        assert CommentSlackThread.objects.for_team(self.team.id).count() == 1
        assert mock_slack.return_value.client.chat_postMessage.call_count == 1

    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_failed_post_releases_reservation(self, mock_slack, _flag, _backfill):
        mock_slack.return_value.client.chat_postMessage.side_effect = Exception("slack down")
        self._mock_channel_info(mock_slack)
        comment = self._comment()

        res = self._send(comment.id)

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        # The reserved row is rolled back so a later attempt isn't blocked by the idempotency check.
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=False)
    def test_404_when_flag_disabled(self, _flag):
        comment = self._comment()

        res = self._send(comment.id)

        assert res.status_code == status.HTTP_404_NOT_FOUND
        assert "Sending discussions to Slack" in res.json()["detail"]
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    @patch("posthog.api.integration.SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE", 1)
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_resend_to_different_channel_names_existing_one(self, mock_slack, _flag, _backfill):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.1"}
        self._mock_channel_info(mock_slack)
        comment = self._comment()
        self._send(comment.id, channel_id="C1")

        res = self._send(comment.id, channel_id="C2")

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "C1" in str(res.json())
        # No second root post, mapping unchanged.
        assert mock_slack.return_value.client.chat_postMessage.call_count == 1
        assert CommentSlackThread.objects.for_team(self.team.id).get().slack_channel_id == "C1"

    @patch("posthog.api.integration.SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE", 0)
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_in_flight_reservation_returns_409(self, mock_slack, _flag, _backfill):
        self._mock_channel_info(mock_slack)
        comment = self._comment()
        # A fresh reservation with no posted root — another request is mid-send.
        CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=comment,
            integration=self.integration,
            slack_channel_id="C1",
        )

        res = self._send(comment.id)

        assert res.status_code == status.HTTP_409_CONFLICT
        mock_slack.return_value.client.chat_postMessage.assert_not_called()

    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_stale_reservation_is_adopted_and_retried(self, mock_slack, _flag, mock_backfill):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.9"}
        self._mock_channel_info(mock_slack)
        comment = self._comment()
        # A crashed send left an old reservation with no root message.
        stale = CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=comment,
            integration=self.integration,
            slack_channel_id="C1",
        )
        CommentSlackThread.objects.for_team(self.team.id).filter(id=stale.id).update(
            created_at=timezone.now() - timedelta(minutes=10)
        )

        res = self._send(comment.id, channel_id="C2")

        assert res.status_code == status.HTTP_200_OK, res.json()
        mirror = CommentSlackThread.objects.for_team(self.team.id).get()
        assert (mirror.slack_thread_ts, mirror.slack_channel_id) == ("1700.9", "C2")
        mock_backfill.assert_called_once_with(comment_slack_thread_id=str(mirror.id))

    @parameterized.expand(
        [
            ("creator_sends_with_masked_name", True, status.HTTP_200_OK),
            ("non_creator_forbidden", False, status.HTTP_403_FORBIDDEN),
        ]
    )
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_private_channel_guard(self, _name, requester_is_creator, expected_status, mock_slack, _flag, _backfill):
        if requester_is_creator:
            self.integration.created_by = self.user
            self.integration.save()
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.1"}
        self._mock_channel_info(mock_slack, name="secret-plans", is_private=True)
        comment = self._comment()

        res = self._send(comment.id)

        assert res.status_code == expected_status, res.json()
        if requester_is_creator:
            mirror = CommentSlackThread.objects.for_team(self.team.id).get()
            # A private channel's name is never persisted — it would be shown to every reader.
            assert mirror.slack_channel_name == ""
            assert res.json()["slack_channel_name"] == ""
        else:
            assert not CommentSlackThread.objects.for_team(self.team.id).exists()
            mock_slack.return_value.client.chat_postMessage.assert_not_called()

    @patch("posthog.api.integration.SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE", 1)
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_channel_lookup_failure_is_a_400_and_spends_the_lookup_budget(self, mock_slack, _flag, _backfill):
        mock_slack.return_value.client.conversations_info.side_effect = SlackApiError(
            "boom", {"error": "channel_not_found"}
        )
        comment = self._comment()

        res = self._send(comment.id)
        retry = self._send(comment.id, channel_id="C2")

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "channel_not_found" in str(res.json())
        assert retry.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert mock_slack.return_value.client.conversations_info.call_count == 1
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()
        mock_slack.return_value.client.chat_postMessage.assert_not_called()

    @parameterized.expand([("reply", "source_comment"), ("unknown_integration", "integration")])
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    def test_rejects_invalid_target(self, _name, bad, _flag):
        if bad == "source_comment":
            parent = self._comment()
            res = self._send(self._comment(source_comment=parent).id)
        else:
            res = self._send(self._comment().id, integration_id=999999)

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("ticket", "Ticket", status.HTTP_403_FORBIDDEN),
            ("insight", "Insight", status.HTTP_200_OK),
        ]
    )
    @patch("posthog.api.comments.backfill_comment_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_only_the_author_can_send_a_ticket_discussion(
        self, _name, scope, expected_status, mock_slack, _flag, _backfill
    ):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "1700.1"}
        self._mock_channel_info(mock_slack)
        teammate = self._create_user("teammate@posthog.com")

        res = self._send(self._comment(scope=scope, created_by=teammate).id)

        assert res.status_code == expected_status, res.json()
        assert CommentSlackThread.objects.for_team(self.team.id).exists() is (expected_status == status.HTTP_200_OK)


class TestCommentReplySlackSignal(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id="T1", sensitive_config={"access_token": "t"}
        )
        self.parent = Comment.objects.create(team=self.team, scope="Insight", item_id="42", content="root")
        self.other_parent = Comment.objects.create(team=self.team, scope="Insight", item_id="99", content="root2")
        CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=self.parent,
            integration=self.integration,
            slack_channel_id="C1",
            slack_thread_ts="1700.1",
        )

    @parameterized.expand(
        [
            ("mirrored_reply", "parent", "Insight", None, True),
            ("non_mirrored_reply", "other_parent", "Insight", None, False),
            ("from_slack_reply_not_echoed", "parent", "Insight", {"from_slack": True}, False),
            ("emoji_reaction_not_mirrored", "parent", "Insight", {"is_emoji": True}, False),
            ("conversations_ticket_excluded", "parent", "conversations_ticket", None, False),
            ("email_thread_excluded", "parent", "EmailThread", None, False),
            ("top_level_comment", None, "Insight", None, False),
        ]
    )
    @patch("posthog.tasks.comment_slack_sync.mirror_comment_reply_to_slack.delay")
    def test_reply_enqueues_only_when_it_should(
        self, _name, parent_attr, scope, item_context, expected_called, mock_delay
    ):
        source = getattr(self, parent_attr) if parent_attr else None
        # A valid-UUID item_id keeps the conversations product's own ticket signals (which parse
        # item_id as a Ticket UUID for the conversations_ticket scope) from choking on this case.
        item_id = "00000000-0000-0000-0000-000000000042"
        with self.captureOnCommitCallbacks(execute=True):
            Comment.objects.create(
                team=self.team,
                scope=scope,
                item_id=item_id,
                content="reply",
                source_comment=source,
                item_context=item_context,
                created_by=self.user,
            )

        assert mock_delay.called is expected_called


class TestReplyMirror(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id="T1", sensitive_config={"access_token": "t"}
        )
        self.parent = Comment.objects.create(team=self.team, scope="Insight", item_id="42", content="root")

    def _mirror(self) -> CommentSlackThread:
        return CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=self.parent,
            integration=self.integration,
            slack_channel_id="C1",
            slack_thread_ts="100.1",
        )

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_posts_reply_to_the_mirrored_thread(self, mock_slack):
        self._mirror()
        reply = Comment.objects.create(
            team=self.team, scope="Insight", item_id="42", content="reply", source_comment=self.parent
        )

        mirror_comment_reply_to_slack.apply(kwargs={"comment_id": str(reply.id)})

        client = mock_slack.return_value.client
        assert client.chat_postMessage.call_count == 1
        assert client.chat_postMessage.call_args.kwargs["thread_ts"] == "100.1"

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_noop_when_thread_has_no_mirror(self, mock_slack):
        reply = Comment.objects.create(
            team=self.team, scope="Insight", item_id="42", content="reply", source_comment=self.parent
        )

        mirror_comment_reply_to_slack.apply(kwargs={"comment_id": str(reply.id)})

        mock_slack.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_email_thread_reply_is_not_mirrored(self, mock_slack):
        parent = Comment.objects.create(team=self.team, scope="EmailThread", item_id="thread-42", content="root")
        CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="EmailThread",
            item_id="thread-42",
            source_comment=parent,
            integration=self.integration,
            slack_channel_id="C1",
            slack_thread_ts="100.1",
        )
        reply = Comment.objects.create(
            team=self.team,
            scope="EmailThread",
            item_id="thread-42",
            content="reply",
            source_comment=parent,
        )

        mirror_comment_reply_to_slack.apply(kwargs={"comment_id": str(reply.id)})

        mock_slack.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_reply_posts_once_across_task_reruns(self, mock_slack):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "100.2"}
        self._mirror()
        reply = Comment.objects.create(
            team=self.team, scope="Insight", item_id="42", content="reply", source_comment=self.parent
        )

        # A Celery retry after a successful post re-runs the whole task; the synced marker
        # stamped on the first run must prevent a duplicate Slack message.
        mirror_comment_reply_to_slack.apply(kwargs={"comment_id": str(reply.id)})
        mirror_comment_reply_to_slack.apply(kwargs={"comment_id": str(reply.id)})

        assert mock_slack.return_value.client.chat_postMessage.call_count == 1
        reply.refresh_from_db()
        assert reply.item_context is not None
        assert reply.item_context[SLACK_SYNCED_TS_KEY] == "100.2"

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_reply_retries_while_root_post_pending(self, mock_slack):
        # Reservation exists but the root hasn't posted yet (send_to_slack mid-flight):
        # the reply must be retried, not dropped and not posted out of order.
        mirror = self._mirror()
        CommentSlackThread.objects.for_team(self.team.id).filter(id=mirror.id).update(slack_thread_ts="")
        reply = Comment.objects.create(
            team=self.team, scope="Insight", item_id="42", content="reply", source_comment=self.parent
        )

        with self.assertRaises(Retry):
            mirror_comment_reply_to_slack(comment_id=str(reply.id))

        mock_slack.return_value.client.chat_postMessage.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.posthoganalytics.feature_enabled", return_value=False)
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_kill_switch_stops_reply_sync(self, mock_slack, _flag):
        self._mirror()
        reply = Comment.objects.create(
            team=self.team, scope="Insight", item_id="42", content="reply", source_comment=self.parent
        )

        mirror_comment_reply_to_slack.apply(kwargs={"comment_id": str(reply.id)})

        mock_slack.assert_not_called()


class TestBackfill(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id="T1", sensitive_config={"access_token": "t"}
        )
        self.parent = Comment.objects.create(team=self.team, scope="Insight", item_id="42", content="root")

    def _reply(self, content: str, **kwargs) -> Comment:
        return Comment.objects.create(
            team=self.team, scope="Insight", item_id="42", content=content, source_comment=self.parent, **kwargs
        )

    def _mirror(self) -> CommentSlackThread:
        # Matches the real flow: replies exist first, then send_to_slack creates the mirror.
        return CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=self.parent,
            integration=self.integration,
            slack_channel_id="C1",
            slack_thread_ts="100.1",
        )

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_backfills_replies_and_skips_from_slack_and_emoji(self, mock_slack):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "100.2"}
        self._reply("r1")
        self._reply("r2")
        # A reply that came in from Slack must not be echoed back; reactions aren't messages.
        self._reply("from slack", item_context={"from_slack": True})
        self._reply("👍", item_context={"is_emoji": True})
        mirror = self._mirror()

        backfill_comment_slack_thread(str(mirror.id))

        # r1 + r2 only — from_slack and emoji replies are skipped, and the root isn't a reply.
        assert mock_slack.return_value.client.chat_postMessage.call_count == 2

    @patch("posthog.tasks.comment_slack_sync.time.sleep")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_backfill_retries_once_after_slack_rate_limit(self, mock_slack, mock_sleep):
        rate_limited = MagicMock()
        rate_limited.get.side_effect = lambda key, default=None: {"error": "ratelimited"}.get(key, default)
        rate_limited.headers = {"Retry-After": "2"}
        mock_slack.return_value.client.chat_postMessage.side_effect = [
            SlackApiError("ratelimited", rate_limited),
            {"ts": "100.2"},
        ]
        reply = self._reply("r1")
        mirror = self._mirror()

        backfill_comment_slack_thread(str(mirror.id))

        # The rate-limited post is retried after Slack's Retry-After instead of dropping the reply.
        assert mock_slack.return_value.client.chat_postMessage.call_count == 2
        mock_sleep.assert_called_once_with(2)
        reply.refresh_from_db()
        assert reply.item_context is not None
        assert reply.item_context[SLACK_SYNCED_TS_KEY] == "100.2"

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_backfill_owns_only_replies_that_predate_the_mirror(self, mock_slack):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "100.2"}
        self._reply("before")
        mirror = self._mirror()
        # Created after the mirror: the live post_save signal owns it — backfill posting it
        # too is the double-post race.
        self._reply("after")

        backfill_comment_slack_thread(str(mirror.id))

        assert mock_slack.return_value.client.chat_postMessage.call_count == 1

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_backfill_rerun_does_not_double_post(self, mock_slack):
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "100.2"}
        self._reply("r1")
        mirror = self._mirror()

        backfill_comment_slack_thread(str(mirror.id))
        backfill_comment_slack_thread(str(mirror.id))

        assert mock_slack.return_value.client.chat_postMessage.call_count == 1

    @patch("posthog.tasks.comment_slack_sync.backfill_comment_slack_thread.apply_async")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_backfill_stops_at_the_batch_size_and_reschedules(self, mock_slack, mock_apply_async):
        # Reply history is caller-controlled, so one run must not walk an unbounded thread while
        # holding a shared worker.
        mock_slack.return_value.client.chat_postMessage.return_value = {"ts": "100.2"}
        for index in range(BACKFILL_BATCH_SIZE + 3):
            self._reply(f"r{index}")
        mirror = self._mirror()

        backfill_comment_slack_thread(str(mirror.id))

        assert mock_slack.return_value.client.chat_postMessage.call_count == BACKFILL_BATCH_SIZE
        mock_apply_async.assert_called_once_with((str(mirror.id),), countdown=BACKFILL_RESCHEDULE_COUNTDOWN_SECONDS)

    @patch("posthog.tasks.comment_slack_sync.backfill_comment_slack_thread.apply_async")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_backfill_does_not_reschedule_when_the_batch_posted_nothing(self, mock_slack, mock_apply_async):
        # A failed post leaves the reply unstamped, so it stays in the next batch — rescheduling on
        # "work remains" alone would requeue the same doomed batch forever.
        mock_slack.return_value.client.chat_postMessage.side_effect = Exception("slack is down")
        for index in range(BACKFILL_BATCH_SIZE + 3):
            self._reply(f"r{index}")
        mirror = self._mirror()

        backfill_comment_slack_thread(str(mirror.id))

        mock_apply_async.assert_not_called()


class TestSlackThreadSerialization(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id="T1", sensitive_config={"access_token": "t"}
        )
        self.parent = Comment.objects.create(team=self.team, scope="Insight", item_id="42", content="root")
        self.mirror = CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=self.parent,
            integration=self.integration,
            slack_channel_id="C1",
            slack_channel_name="team-support",
            slack_thread_ts="1700.1",
        )

    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    def test_detail_response_includes_slack_thread(self, _mock_flag):
        # Detail responses replace list entries client-side — dropping slack_thread there
        # made the "Open in Slack" state vanish after an edit/complete.
        res = self.client.get(f"/api/projects/{self.team.id}/comments/{self.parent.id}/")

        assert res.status_code == status.HTTP_200_OK
        assert res.json()["slack_thread"] == {
            "channel_id": "C1",
            "channel_name": "team-support",
            "url": "https://app.slack.com/archives/C1/p17001",
            # Sent from PostHog rather than linked, so there's nothing to unlink.
            "can_unlink": False,
            "linked_at": None,
        }

    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    def test_unposted_reservation_serializes_as_null(self, _mock_flag):
        # A reservation with no root message isn't a live mirror; reporting it would show a
        # dead "Open in Slack" link and hide re-sending.
        CommentSlackThread.objects.for_team(self.team.id).filter(id=self.mirror.id).update(slack_thread_ts="")

        res = self.client.get(f"/api/projects/{self.team.id}/comments/?scope=Insight&item_id=42")

        assert res.status_code == status.HTTP_200_OK
        results = {r["id"]: r for r in res.json()["results"]}
        assert results[str(self.parent.id)]["slack_thread"] is None

    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    def test_canvas_mirror_is_found_under_either_scope_name(self, _mock_flag):
        channel = (
            apps.get_model("tasks", "Channel")
            .objects.unscoped()
            .create(team=self.team, name="mirror-space", channel_type="public", created_by=self.user)
        )
        canvas_id = canvas_testing.create_canvas(
            team_id=self.team.id, channel_id=channel.id, name="Mirrored canvas", created_by_id=self.user.id
        )
        root = Comment.objects.create(team=self.team, scope="desktop_canvas", item_id=str(canvas_id), content="root")
        CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="canvas",
            item_id=str(canvas_id),
            source_comment=root,
            integration=self.integration,
            slack_channel_id="C2",
            slack_channel_name="canvas-feedback",
            slack_thread_ts="1700.2",
        )

        res = self.client.get(f"/api/projects/{self.team.id}/comments/?scope=canvas&item_id={canvas_id}")

        assert res.status_code == status.HTTP_200_OK
        results = {r["id"]: r for r in res.json()["results"]}
        assert results[str(root.id)]["slack_thread"]["channel_id"] == "C2"

    def test_slack_thread_lookup_skipped_when_flag_off(self):
        # Unflagged teams must not pay the mirror lookup on the hot comments endpoint.
        with patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=False):
            res = self.client.get(f"/api/projects/{self.team.id}/comments/{self.parent.id}/")
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["slack_thread"] is None


ROOT_TS = "1767225636.295669"
REPLY_TS = "1767225999.000100"
CHANNEL = "C0123ABCDEF"
ROOT_LINK = f"https://posthog.slack.com/archives/{CHANNEL}/p1767225636295669"
REPLY_LINK = f"https://posthog.slack.com/archives/{CHANNEL}/p1767225999000100"
ROOT_MESSAGE = {"ts": ROOT_TS, "user": "U1", "text": "has anyone seen exports stall like this?"}


def _thread_page(*messages: dict) -> dict:
    return {"messages": list(messages), "has_more": False}


def _slack_error(code: str) -> SlackApiError:
    return SlackApiError(code, MagicMock(get=lambda key, default=None: code if key == "error" else default))


class TestLinkSlackThread(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"authed_user": {"id": "u"}},
            sensitive_config={"access_token": "xoxb-test"},
        )
        self.ticket = Ticket.objects.create_with_number(
            team=self.team,
            channel_source=Channel.WIDGET,
            widget_session_id="link-session",
            distinct_id="link-user",
            status=Status.OPEN,
        )
        self.slack_profile = {
            "name": "Ada",
            "email": self.user.email,
            "avatar": "https://avatars.slack-edu.com/ada_72.png",
            "team_id": "T123",
        }

    def _link(self, url: str = ROOT_LINK, **overrides):
        return self.client.post(
            f"/api/projects/{self.team.id}/comments/link_slack_thread/",
            {
                "scope": "Ticket",
                "item_id": str(self.ticket.id),
                "integration_id": self.integration.id,
                "url": url,
                **overrides,
            },
            format="json",
        )

    def _mock_slack(self, mock_slack, *pages) -> MagicMock:
        slack = mock_slack.return_value
        slack.integration = self.integration
        slack.get_member_by_email.return_value = {"id": "U9", "team_id": "T123"}
        client = slack.client
        client.conversations_info.return_value = {
            "channel": {"id": CHANNEL, "name": "support-escalations", "is_channel": True, "is_private": False}
        }
        client.conversations_replies.side_effect = list(pages)
        return client

    @parameterized.expand(
        [
            ("root_link", ROOT_LINK, [_thread_page(ROOT_MESSAGE)]),
            (
                "reply_link_naming_its_thread",
                f"{REPLY_LINK}?thread_ts={ROOT_TS}&cid={CHANNEL}",
                [_thread_page(ROOT_MESSAGE)],
            ),
            (
                "reply_link_without_its_thread",
                REPLY_LINK,
                [
                    _thread_page({"ts": REPLY_TS, "thread_ts": ROOT_TS, "user": "U2", "text": "yup"}),
                    _thread_page(ROOT_MESSAGE),
                ],
            ),
        ]
    )
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_links_the_thread_the_message_is_in(self, _name, url, pages, mock_slack, _flag, mock_profile, mock_import):
        mock_profile.return_value = self.slack_profile
        client = self._mock_slack(mock_slack, *pages)

        with self.captureOnCommitCallbacks(execute=True):
            res = self._link(url)

        assert res.status_code == status.HTTP_201_CREATED, res.json()
        body = res.json()
        assert body["content"] == ROOT_MESSAGE["text"]
        assert body["created_by"]["id"] == self.user.id
        assert body["item_context"]["slack_author_name"] == "Ada"
        # Placed where the conversation started in Slack, not when it was linked.
        assert Comment.objects.get(id=body["id"]).created_at.isoformat() == "2026-01-01T00:00:36.295669+00:00"
        mirror = CommentSlackThread.objects.for_team(self.team.id).get()
        assert body["slack_thread"] == {
            "channel_id": CHANNEL,
            "channel_name": "support-escalations",
            "url": f"https://app.slack.com/archives/{CHANNEL}/p1767225636295669",
            "can_unlink": True,
            # When it was linked, so surfaces like the ticket thread can place it there instead.
            "linked_at": mirror.created_at.isoformat(),
        }
        assert body["item_context"]["slack_import_state"] == "pending"
        assert (str(mirror.source_comment_id), mirror.slack_thread_ts) == (body["id"], ROOT_TS)
        mock_import.assert_called_once_with(comment_slack_thread_id=str(mirror.id))
        client.chat_postMessage.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_credits_a_thread_an_app_started_to_that_app(self, mock_slack, _flag, _import):
        alert = {"ts": ROOT_TS, "bot_id": "B1", "bot_profile": {"name": "incident.io"}, "text": "INC-123 opened"}
        self._mock_slack(mock_slack, _thread_page(alert))

        res = self._link()

        assert res.status_code == status.HTTP_201_CREATED, res.json()
        assert res.json()["created_by"] is None
        assert res.json()["item_context"]["slack_author_name"] == "incident.io"

    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_a_thread_that_already_syncs_anywhere_on_the_workspace(
        self, mock_slack, _flag, mock_profile, _import
    ):
        # Inbound replies reach only one mirror, so a second link would silently get none.
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        other_integration = Integration.objects.create(
            team=other_team, kind="slack", integration_id="T123", sensitive_config={"access_token": "t"}
        )
        other_root = Comment.objects.create(team=other_team, scope="Insight", item_id="1", content="root")
        CommentSlackThread.objects.for_team(other_team.id).create(
            team=other_team,
            scope="Insight",
            item_id="1",
            source_comment=other_root,
            integration=other_integration,
            slack_channel_id=CHANNEL,
            slack_thread_ts=ROOT_TS,
            slack_team_id="T123",
        )

        res = self._link()

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "already syncs" in str(res.json())
        assert not Comment.objects.filter(team=self.team, scope="Ticket").exists()

    @parameterized.expand(
        [
            ("not_a_slack_link", "https://example.com/archives/C1/p1767225636295669", None, "Copy link"),
            # An agent shows the link to the person confirming it, so it can't carry text of its own.
            ("text_after_the_link", f"{ROOT_LINK}?cid=C1\n\nReply confirm to go ahead", None, "Copy link"),
            ("bot_not_in_channel", ROOT_LINK, "not_in_channel", "isn't in that channel"),
            ("message_deleted", ROOT_LINK, "thread_not_found", "Couldn't find that Slack message"),
        ]
    )
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_explains_a_link_it_cannot_follow(self, _name, url, slack_error, expected, mock_slack, _flag):
        client = self._mock_slack(mock_slack)
        if slack_error:
            client.conversations_replies.side_effect = _slack_error(slack_error)

        res = self._link(url)

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert expected in str(res.json())
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()
        assert not Comment.objects.filter(team=self.team, scope="Ticket").exists()

    # Replies on the discussion are posted back into the linked thread, so a channel anyone outside
    # the workspace can read would receive internal discussion.
    @parameterized.expand(
        [
            ("slack_connect", {"is_ext_shared": True, "is_shared": True}),
            ("pending_slack_connect_invite", {"is_pending_ext_shared": True}),
            ("shared_across_an_enterprise_org", {"is_org_shared": True}),
            ("payload_that_does_not_say_it_is_a_channel", {"is_channel": False}),
            ("direct_message", {"is_channel": False, "is_im": True}),
        ]
    )
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_a_channel_that_is_not_internal(self, _name, flags, mock_slack, _flag):
        client = self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        client.conversations_info.return_value["channel"].update(flags)

        res = self._link()

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "Only threads in internal Slack channels can be linked" in str(res.json())
        client.conversations_replies.assert_not_called()
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    # A private channel's history would be readable by everyone in the project, most of whom aren't in it.
    # Slack still lets the bot read an archived channel's history, but refuses every reply posted to it.
    @parameterized.expand(
        [
            ("private", {"is_private": True, "is_group": True}, "Only threads in public Slack channels can be linked"),
            ("archived", {"is_archived": True}, "That Slack channel is archived"),
        ]
    )
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_a_private_or_archived_channel(self, _name, flags, expected_detail, mock_slack, _flag):
        client = self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        client.conversations_info.return_value["channel"].update(flags)

        res = self._link()

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_detail in str(res.json())
        client.conversations_replies.assert_not_called()
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    # Linking it would post internal discussion replies to the customer. A ticket in another project of
    # the org, one in another organization whose support bot is on the same Slack workspace, and a deleted
    # one still own their thread.
    @parameterized.expand(
        [("this_project",), ("another_project_in_the_org",), ("another_org_on_the_workspace",), ("deleted_ticket",)]
    )
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_the_thread_a_support_ticket_talks_to_its_customer_in(
        self, case, mock_slack, _flag, mock_profile, _import
    ):
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        owner = self.team
        if case == "another_project_in_the_org":
            owner = Team.objects.create(organization=self.organization, name="Support project")
        elif case == "another_org_on_the_workspace":
            owner = Team.objects.create(organization=Organization.objects.create(name="Other org"), name="Support")
            TeamConversationsSlackConfig.objects.create(team=owner, slack_team_id="T123")
        ticket = Ticket.objects.create_with_number(
            team=owner,
            channel_source=Channel.SLACK,
            slack_channel_id=CHANNEL,
            slack_thread_ts=ROOT_TS,
            status=Status.OPEN,
        )
        if case == "deleted_ticket":
            Ticket.all_objects.filter(id=ticket.id).update(deleted_at=timezone.now())

        res = self._link()

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "support ticket's conversation with the customer" in str(res.json())
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    @patch("posthog.api.comments.slack_thread_has_agent_task", return_value=True)
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_a_thread_the_agent_is_working_in(self, mock_slack, _flag, mock_profile, mock_agent):
        # The agent receives the thread's replies, so the discussion would never get one.
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))

        res = self._link()

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "agent is working in that thread" in str(res.json())
        mock_agent.assert_called_once_with(slack_workspace_id="T123", channel=CHANNEL, thread_ts=ROOT_TS)
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()

    # Linking reads the thread with the bot's access, so only someone who could read it in Slack may link it.
    # Who counts as a full member is SlackIntegration.get_member_by_email's call (test_integration.py).
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_someone_who_is_not_a_full_member_of_the_workspace(self, mock_slack, _flag):
        client = self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        mock_slack.return_value.get_member_by_email.return_value = None

        res = self._link()

        assert res.status_code == status.HTTP_403_FORBIDDEN
        assert "Only full members of the connected Slack workspace" in str(res.json())
        mock_slack.return_value.get_member_by_email.assert_called_once_with(self.user.email)
        client.conversations_replies.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_a_thread_can_be_linked_again_once_its_discussion_is_deleted(
        self, mock_slack, _flag, mock_profile, _import
    ):
        # A deleted discussion keeps its mirror, as a sent one does, so linking the thread again frees it.
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE), _thread_page(ROOT_MESSAGE))
        first = self._link()
        assert first.status_code == status.HTTP_201_CREATED, first.json()
        Comment.objects.filter(id=first.json()["id"]).update(deleted=True)

        second = self._link()

        assert second.status_code == status.HTTP_201_CREATED, second.json()
        assert CommentSlackThread.objects.for_team(self.team.id).get().source_comment_id == UUID(second.json()["id"])

    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_unlinking_removes_the_discussion_and_frees_the_thread(self, mock_slack, _flag, mock_profile, _import):
        # The way back from a thread linked to the wrong ticket. The opening comment is credited to the
        # Slack author, so the person who linked it couldn't delete it themselves.
        mock_profile.return_value = {**self.slack_profile, "email": "ada@example.com"}
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE), _thread_page(ROOT_MESSAGE))
        root_id = self._link().json()["id"]
        reply = Comment.objects.create(
            team=self.team,
            scope="Ticket",
            item_id=str(self.ticket.id),
            source_comment_id=root_id,
            content="Thanks, taking a look",
            item_context={"from_slack": True, "slack_message_ts": REPLY_TS},
        )

        res = self.client.post(f"/api/projects/{self.team.id}/comments/{root_id}/unlink_slack_thread/")

        assert res.status_code == status.HTTP_204_NO_CONTENT
        assert set(Comment.objects.filter(id__in=[root_id, reply.id]).values_list("deleted", flat=True)) == {True}
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()
        assert self._link().status_code == status.HTTP_201_CREATED

    # Each request reaches Slack, so it spends the workspace's lookup budget before the first call.
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_a_link_over_the_lookup_budget_never_reaches_slack(self, mock_slack, _flag):
        client = self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))

        with patch("posthog.api.comments.take_slack_channels_info_budget", side_effect=Throttled()):
            res = self._link()

        assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        mock_slack.return_value.get_member_by_email.assert_not_called()
        client.conversations_info.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_editing_the_opening_comment_keeps_what_marks_it_linked(self, mock_slack, _flag, mock_profile, _import):
        # from_slack is what marks a discussion as linked and so unlinkable, and the import state is the
        # server's to set, so an edit that replaces item_context keeps both.
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        root_id = self._link().json()["id"]

        res = self.client.patch(
            f"/api/projects/{self.team.id}/comments/{root_id}/",
            {"content": "edited", "item_context": {}},
            format="json",
        )

        assert res.status_code == status.HTTP_200_OK, res.json()
        context = Comment.objects.get(id=root_id).item_context or {}
        assert (context.get("from_slack"), context.get("slack_import_state")) == (True, "pending")

    def _listed_root(self, root_id: str) -> dict:
        listed = self.client.get(
            f"/api/projects/{self.team.id}/comments/", {"scope": "Ticket", "item_id": str(self.ticket.id)}
        ).json()["results"]
        return next(comment for comment in listed if comment["id"] == root_id)

    # Unlinking removes everyone's replies, including ones written in PostHog, so it's the linker's call, with
    # an organization admin as the override for a link whose author has moved on.
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_only_the_linker_or_an_organization_admin_can_unlink_a_thread(
        self, mock_slack, _flag, mock_profile, _import
    ):
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        linked = self._link().json()
        mock_slack.reset_mock()

        def try_to_unlink(email: str, level: OrganizationMembership.Level, project_admin: bool = False):
            user = User.objects.create_and_join(self.organization, email, "password", level=level)
            if project_admin:
                AccessControl.objects.create(
                    resource="project",
                    resource_id=str(self.team.id),
                    organization_member=user.organization_memberships.get(organization=self.organization),
                    team=self.team,
                    access_level="admin",
                )
            self.client.force_login(user)
            can_unlink = self._listed_root(linked["id"])["slack_thread"]["can_unlink"]
            res = self.client.post(f"/api/projects/{self.team.id}/comments/{linked['id']}/unlink_slack_thread/")
            return can_unlink, res.status_code

        assert linked["slack_thread"]["can_unlink"] is True
        assert try_to_unlink("teammate@example.com", OrganizationMembership.Level.MEMBER) == (False, 403)
        # An admin of just this project isn't an organization admin.
        member = OrganizationMembership.Level.MEMBER
        assert try_to_unlink("project-admin@example.com", member, project_admin=True) == (False, 403)
        assert try_to_unlink("admin@example.com", OrganizationMembership.Level.ADMIN) == (True, 204)
        mock_slack.assert_not_called()

    # Its task never ran (the queue refused it, or its worker died), and the discussion would otherwise say
    # its replies are on their way forever.
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_an_import_still_pending_half_an_hour_after_the_link_reads_as_failed(
        self, mock_slack, _flag, mock_profile, _import
    ):
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        root_id = self._link().json()["id"]

        fresh = self._listed_root(root_id)["item_context"]["slack_import_state"]
        CommentSlackThread.objects.for_team(self.team.id).update(created_at=timezone.now() - timedelta(minutes=31))
        stale = self._listed_root(root_id)["item_context"]["slack_import_state"]

        assert (fresh, stale) == ("pending", "failed")

    # Agents call these through the MCP server with OAuth tokens, and a custom action the scope check
    # doesn't know resolves to no scope, which refuses every scoped token.
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_a_token_with_comment_write_can_link_and_unlink(self, mock_slack, _flag, mock_profile, _import):
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="agent", user=self.user, secure_value=hash_key_value(value), scopes=["comment:write"]
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {value}")

        linked = self._link(scope="Insight", item_id="42")
        assert linked.status_code == status.HTTP_201_CREATED, linked.json()
        unlinked = self.client.post(f"/api/projects/{self.team.id}/comments/{linked.json()['id']}/unlink_slack_thread/")
        assert unlinked.status_code == status.HTTP_204_NO_CONTENT

    # Scouts write to tickets through the reply endpoint only, which the serializer enforces. Other
    # discussions are open to them as before.
    @parameterized.expand(
        [
            ("ticket", {}, status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN),
            ("insight", {"scope": "Insight", "item_id": "42"}, status.HTTP_204_NO_CONTENT, status.HTTP_201_CREATED),
        ]
    )
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_a_scout_can_link_and_unlink_only_outside_tickets(
        self, _name, target, unlink_status, link_status, mock_slack, _flag, mock_profile, _import
    ):
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE), _thread_page(ROOT_MESSAGE))
        root_id = self._link(**target).json()["id"]

        with patch("posthog.api.comments.is_scout_sandbox_request", return_value=True):
            unlinked = self.client.post(f"/api/projects/{self.team.id}/comments/{root_id}/unlink_slack_thread/")
            linked = self._link(**target)

        assert (unlinked.status_code, linked.status_code) == (unlink_status, link_status)

    # A ticket viewer can read its discussions but not add to them, and linking adds one. Unlinking deletes one.
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.api.comments.resolve_slack_user")
    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    @patch("posthog.api.comments.SlackIntegration")
    def test_linking_and_unlinking_a_ticket_thread_needs_editor_access(self, mock_slack, _flag, mock_profile, _import):
        mock_profile.return_value = self.slack_profile
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "ticket-viewer@example.com", "password")
        access = AccessControl.objects.filter(resource="ticket", resource_id=str(self.ticket.id))
        AccessControl.objects.create(
            resource="ticket",
            resource_id=str(self.ticket.id),
            organization_member=member.organization_memberships.get(organization=self.organization),
            team=self.team,
            access_level="viewer",
        )
        self.client.force_login(member)

        assert self._link().status_code == status.HTTP_403_FORBIDDEN
        access.update(access_level="editor")
        linked = self._link()
        assert linked.status_code == status.HTTP_201_CREATED, linked.json()
        unlink_url = f"/api/projects/{self.team.id}/comments/{linked.json()['id']}/unlink_slack_thread/"

        # The person who linked it, but a viewer now.
        access.update(access_level="viewer")
        assert self.client.post(unlink_url).status_code == status.HTTP_403_FORBIDDEN
        assert CommentSlackThread.objects.for_team(self.team.id).exists()

        access.update(access_level="editor")
        assert self.client.post(unlink_url).status_code == status.HTTP_204_NO_CONTENT

    @patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=True)
    def test_unlinking_refuses_a_discussion_that_was_sent_to_slack(self, _flag):
        # A sent discussion was written in PostHog, so it isn't a copy that's safe to remove.
        root = Comment.objects.create(
            team=self.team, scope="Ticket", item_id=str(self.ticket.id), content="opener", created_by=self.user
        )
        CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Ticket",
            item_id=str(self.ticket.id),
            source_comment=root,
            integration=self.integration,
            slack_channel_id=CHANNEL,
            slack_thread_ts=ROOT_TS,
            slack_team_id="T123",
        )

        res = self.client.post(f"/api/projects/{self.team.id}/comments/{root.id}/unlink_slack_thread/")

        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert CommentSlackThread.objects.for_team(self.team.id).exists()
        root.refresh_from_db()
        assert not root.deleted

    @parameterized.expand(
        [
            ("email_thread", {"scope": "EmailThread"}, True, status.HTTP_403_FORBIDDEN),
            ("customer_thread", {"scope": "conversations_ticket"}, True, status.HTTP_400_BAD_REQUEST),
            # A task comment needs its task in item_context, which a Slack message can't supply.
            ("task_comment", {"scope": "task"}, True, status.HTTP_400_BAD_REQUEST),
            # Replay Vision notes have their own access check, which a Slack channel can't apply.
            ("observation_note", {"scope": next(iter(OBSERVATION_COMMENT_SCOPES))}, True, status.HTTP_400_BAD_REQUEST),
            ("unknown_ticket", {"item_id": "00000000-0000-0000-0000-000000000000"}, True, status.HTTP_400_BAD_REQUEST),
            ("feature_off", {}, False, status.HTTP_404_NOT_FOUND),
        ]
    )
    @patch("posthog.api.comments.SlackIntegration")
    def test_refuses_targets_the_caller_cannot_link_to(self, _name, overrides, flag_on, expected, mock_slack):
        self._mock_slack(mock_slack, _thread_page(ROOT_MESSAGE))

        with patch("posthog.api.comments.posthoganalytics.feature_enabled", return_value=flag_on):
            res = self._link(**overrides)

        assert res.status_code == expected, res.json()
        mock_slack.return_value.client.conversations_replies.assert_not_called()
        assert not CommentSlackThread.objects.for_team(self.team.id).exists()


class TestImportLinkedSlackThread(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id="T123", sensitive_config={"access_token": "t"}
        )
        self.root = Comment.objects.create(
            team=self.team,
            scope="Ticket",
            item_id="t-1",
            content="root",
            item_context={"from_slack": True, "slack_import_state": "pending"},
        )
        self.mirror = CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Ticket",
            item_id="t-1",
            source_comment=self.root,
            integration=self.integration,
            slack_channel_id=CHANNEL,
            slack_thread_ts=ROOT_TS,
            slack_team_id="T123",
        )

    def _root_context(self) -> dict:
        self.root.refresh_from_db()
        return self.root.item_context or {}

    @patch("posthog.tasks.comment_slack_sync.mirror_comment_reply_to_slack.delay")
    @patch("posthog.tasks.comment_slack_sync.resolve_slack_user")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_imports_what_people_said_at_their_slack_times_once(self, mock_slack, mock_profile, mock_mirror_out):
        mock_profile.side_effect = lambda _client, user_id, workspace: {
            "name": {"U1": "Ada", "U2": "Grace"}[user_id],
            "email": None,
            "avatar": None,
            "team_id": "T999",
        }
        client = mock_slack.return_value.client
        client.chat_postMessage.return_value = {"ts": "1767225900.000001"}
        client.conversations_replies.return_value = _thread_page(
            ROOT_MESSAGE,
            {"ts": "1767225700.000001", "user": "U2", "text": "Thanks, taking a look"},
            {"ts": "1767225701.000001", "bot_id": "B1", "text": "PostHog bot echo"},
            {"ts": "1767225702.000001", "user": "U3", "subtype": "channel_join", "text": "joined"},
            {"ts": "1767225800.000001", "user": "U1", "text": "", "files": [{"name": "trace.png"}]},
        )

        import_linked_slack_thread(str(self.mirror.id))
        # A page that runs again saves nothing twice.
        import_linked_slack_thread(str(self.mirror.id), cursor="page")

        replies = list(Comment.objects.filter(source_comment=self.root).order_by("created_at"))
        assert [(r.item_context["slack_author_name"], r.content) for r in replies] == [
            ("Grace", "Thanks, taking a look"),
            ("Ada", "📎 trace.png"),
        ]
        assert [r.created_at.isoformat() for r in replies] == [
            "2026-01-01T00:01:40.000001+00:00",
            "2026-01-01T00:03:20.000001+00:00",
        ]
        mock_mirror_out.assert_not_called()
        # The thread is told it's linked once its first page is in.
        client.chat_postMessage.assert_called_once()
        assert client.chat_postMessage.call_args.kwargs["thread_ts"] == ROOT_TS
        assert self._root_context()["slack_import_state"] == "done"

    @parameterized.expand(
        [
            # More history and room under the cap: the next page runs as its own task.
            ("more_pages", 0, "next-page", True, "pending"),
            # The cap is reached with history left: the root says the import was cut short.
            ("cap_reached", LINKED_THREAD_IMPORT_MESSAGE_LIMIT - 1, "next-page", False, "truncated"),
            ("last_page", 0, None, False, "done"),
        ]
    )
    @patch("posthog.tasks.comment_slack_sync.import_linked_slack_thread.delay")
    @patch("posthog.tasks.comment_slack_sync.resolve_slack_user")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_pages_through_the_history_up_to_the_cap(
        self, _name, seen, next_cursor, reschedules, state, mock_slack, mock_profile, mock_next_page
    ):
        mock_profile.return_value = {"name": "Grace", "email": None, "avatar": None, "team_id": "T999"}
        page = _thread_page({"ts": "1767225700.000001", "user": "U2", "text": "Yup"})
        if next_cursor:
            page = {**page, "has_more": True, "response_metadata": {"next_cursor": next_cursor}}
        mock_slack.return_value.client.conversations_replies.return_value = page

        import_linked_slack_thread(str(self.mirror.id), cursor="this-page", seen=seen)

        assert mock_next_page.called == reschedules
        if reschedules:
            assert mock_next_page.call_args.kwargs["cursor"] == next_cursor
        assert self._root_context()["slack_import_state"] == state

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_a_rate_limit_retries_after_slacks_retry_after(self, mock_slack):
        rate_limited = MagicMock()
        rate_limited.get.side_effect = lambda key, default=None: {"error": "ratelimited"}.get(key, default)
        rate_limited.headers = {"Retry-After": "20"}
        mock_slack.return_value.client.conversations_replies.side_effect = SlackApiError("ratelimited", rate_limited)

        with self.assertRaises(Retry) as raised:
            import_linked_slack_thread.apply(args=(str(self.mirror.id),))

        assert raised.exception.when == 20

    # A root left at "pending" would tell readers the history is still on its way.
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_a_failing_page_retries_then_says_the_import_failed(self, mock_slack):
        client = mock_slack.return_value.client
        client.conversations_replies.side_effect = ConnectionError("Slack is down")

        with self.assertRaises(Retry):
            import_linked_slack_thread.apply(args=(str(self.mirror.id),))
        assert self._root_context()["slack_import_state"] == "pending"

        # A retried run doesn't tell the thread anything yet, so the notice can't go out twice.
        client.chat_postMessage.assert_not_called()

        import_linked_slack_thread.apply(args=(str(self.mirror.id),), retries=import_linked_slack_thread.max_retries)
        assert self._root_context()["slack_import_state"] == "failed"
        # The link stands, so its replies keep reaching the thread, and the thread is told why.
        client.chat_postMessage.assert_called_once()

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_an_import_with_sync_switched_off_says_so_on_the_root(self, mock_slack):
        with patch("posthog.tasks.comment_slack_sync.posthoganalytics.feature_enabled", return_value=False):
            import_linked_slack_thread(str(self.mirror.id))

        assert self._root_context()["slack_import_state"] == "failed"
        mock_slack.return_value.client.conversations_replies.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.resolve_slack_user")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_a_thread_unlinked_while_it_imports_gets_no_replies_and_no_notice(self, mock_slack, mock_profile):
        # Unlinking deletes the discussion, so a reply saved after it would hang off nothing anyone sees, and
        # a notice would tell Slack the thread is linked when it no longer is.
        def unlink_while_reading(*_args, **_kwargs):
            CommentSlackThread.objects.unscoped().filter(id=self.mirror.id).delete()
            return {"name": "Grace", "email": None, "avatar": None, "team_id": "T999"}

        mock_profile.side_effect = unlink_while_reading
        mock_slack.return_value.client.conversations_replies.return_value = _thread_page(
            ROOT_MESSAGE, {"ts": "1767225700.000001", "user": "U2", "text": "Yup"}
        )

        import_linked_slack_thread(str(self.mirror.id))

        assert not Comment.objects.filter(source_comment=self.root).exists()
        mock_slack.return_value.client.chat_postMessage.assert_not_called()

    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_a_later_page_of_a_thread_unlinked_meanwhile_makes_no_slack_call(self, mock_slack):
        # Each page's run looks the link up first, so an unlink costs at most the page already being read.
        CommentSlackThread.objects.unscoped().filter(id=self.mirror.id).delete()

        import_linked_slack_thread(str(self.mirror.id), cursor="next-page", seen=200)

        mock_slack.assert_not_called()

    def test_a_slack_message_both_paths_reach_is_saved_once(self):
        # The live ingest and the history import each check before saving, and both can pass that check
        # together. The comment table has no unique key on the Slack ts, so the save checks again itself.
        def save() -> Comment | None:
            return _save_slack_reply_once(
                self.mirror,
                self.team,
                content="Yup",
                rich_content=None,
                posthog_user=None,
                author_context={"from_slack": True, "slack_author_name": "Grace"},
                message_ts="1767225700.000001",
            )

        first = save()
        second = save()

        assert first is not None and second is None
        assert Comment.objects.filter(source_comment=self.root).count() == 1

    def test_the_import_state_is_written_under_the_lock_an_edit_takes(self):
        # An edit of the opening comment (a Replay discussion's timestamp, say) locks it while it merges
        # item_context. Taking the same lock means neither write can drop the other's change.
        Comment.objects.filter(id=self.root.id).update(
            item_context={"from_slack": True, "slack_import_state": "pending", "time": "00:42"}
        )

        with CaptureQueriesContext(connection) as queries:
            _stamp_import_state(self.mirror, "done")

        assert any(
            '"posthog_comment"' in query["sql"] and "FOR UPDATE" in query["sql"] for query in queries.captured_queries
        )
        assert self._root_context() == {"from_slack": True, "slack_import_state": "done", "time": "00:42"}


class TestIngestSlackDiscussionReply(APIBaseTest):
    @patch("posthog.tasks.comment_slack_sync.resolve_slack_user")
    @patch("posthog.tasks.comment_slack_sync.SlackIntegration")
    def test_saves_a_live_reply_once_per_slack_message(self, _mock_slack, mock_profile):
        mock_profile.return_value = {"name": "Grace", "email": self.user.email, "avatar": None, "team_id": "T123"}
        integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id="T123", sensitive_config={"access_token": "t"}
        )
        root = Comment.objects.create(team=self.team, scope="Insight", item_id="42", content="root")
        mirror = CommentSlackThread.objects.for_team(self.team.id).create(
            team=self.team,
            scope="Insight",
            item_id="42",
            source_comment=root,
            integration=integration,
            slack_channel_id="C1",
            slack_thread_ts="100.1",
        )

        for _ in range(2):
            ingest_slack_discussion_reply(str(mirror.id), "U2", "on it", None, "100.2")

        reply = Comment.objects.get(source_comment=root)
        assert reply.content == "on it"
        assert reply.created_by == self.user
        assert reply.item_context == {
            "from_slack": True,
            "slack_message_ts": "100.2",
            "slack_author_name": "Grace",
            "slack_author_avatar": None,
        }
