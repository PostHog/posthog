import pytest
from unittest.mock import MagicMock, patch

from django.core.cache import cache

from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.api import _report_slack_mention_received
from products.slack_app.backend.facade.api import record_slack_alert_followup_invite_shown


class TestReportSlackMentionReceived:
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create(email="dev@example.com", distinct_id="user-distinct-1")
        OrganizationMembership.objects.create(user=self.user, organization=self.organization)
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T12345",
            sensitive_config={"access_token": "xoxb-test"},
        )

    @parameterized.expand(
        [
            # name, event, user_resolved, thread_reply_count, exp_first, exp_count, exp_identified,
            # exp_event_type
            (
                "first_message_resolved",
                {"type": "app_mention", "channel": "C001", "ts": "1700.0001", "user": "U123"},
                True,
                None,
                True,
                1,
                True,
                "app_mention",
            ),
            (
                "thread_root_is_the_mention_itself",
                {
                    "type": "app_mention",
                    "channel": "C001",
                    "ts": "1700.0001",
                    "thread_ts": "1700.0001",
                    "user": "U123",
                },
                True,
                None,
                True,
                1,
                True,
                "app_mention",
            ),
            # An untagged reply the follow-up mode let through arrives as ``message``, and is the
            # only shape here whose own ts differs from its thread's.
            (
                "untagged_followup_counts_thread_messages",
                {"type": "message", "channel": "C001", "ts": "1700.0009", "thread_ts": "1700.0001", "user": "U123"},
                True,
                3,
                False,
                3,
                True,
                "message",
            ),
            (
                "first_message_unresolved_user",
                {"type": "app_mention", "channel": "C001", "ts": "1700.0001", "user": "U999"},
                False,
                None,
                True,
                1,
                False,
                "app_mention",
            ),
        ]
    )
    @patch("products.slack_app.backend.api.SlackIntegration")
    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api.resolve_posthog_user_from_event")
    def test_capture_properties(
        self,
        _name,
        event,
        user_resolved,
        thread_reply_count,
        exp_first,
        exp_count,
        exp_identified,
        exp_event_type,
        mock_resolve,
        mock_capture,
        mock_slack_integration,
    ):
        mock_resolve.return_value = self.user if user_resolved else None
        if thread_reply_count is not None:
            mock_client = MagicMock()
            mock_client.conversations_replies.return_value = {"messages": [{}] * thread_reply_count}
            mock_slack_integration.return_value.client = mock_client

        _report_slack_mention_received(event, self.integration, "T12345")

        assert mock_capture.call_count == 1
        kwargs = mock_capture.call_args.kwargs
        assert kwargs["event"] == "posthog code slack mention received"
        assert kwargs["send_feature_flags"] is True
        assert kwargs["groups"]["project"] == str(self.team.uuid)

        thread_ts = event.get("thread_ts") or event["ts"]
        expected_distinct_id = "user-distinct-1" if exp_identified else f"slack:T12345:{event['user']}"
        assert kwargs["distinct_id"] == expected_distinct_id

        props = kwargs["properties"]
        assert props["is_first_message_in_session"] is exp_first
        assert props["session_message_count"] == exp_count
        assert props["slack_session_id"] == f"T12345:{event['channel']}:{thread_ts}"
        assert props["slack_thread_ts"] == thread_ts
        # Must track the message, not its thread: the two only diverge on a follow-up, so wiring
        # this to ``thread_ts`` would still look right on every thread-opening mention.
        assert props["slack_message_ts"] == event["ts"]
        assert props["slack_event_type"] == exp_event_type
        assert props["slack_user_id"] == event["user"]
        assert props["posthog_user_identified"] is exp_identified
        assert ("$set" in props) is exp_identified

    @parameterized.expand(
        [
            ("reply_under_the_alert_invite", "1700.0001", "alert"),
            ("reply_in_another_thread", "1700.0002", None),
        ]
    )
    @patch("products.slack_app.backend.api.SlackIntegration")
    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api.resolve_posthog_user_from_event")
    def test_thread_mention_names_the_invite_that_opened_the_thread(
        self, _name, thread_ts, expected_surface, mock_resolve, mock_capture, mock_slack_integration
    ):
        mock_resolve.return_value = self.user
        mock_slack_integration.return_value.client.conversations_replies.return_value = {"messages": [{}] * 2}
        record_slack_alert_followup_invite_shown(self.integration, channel="C-INVITE", message_ts="1700.0001")

        _report_slack_mention_received(
            {"type": "app_mention", "channel": "C-INVITE", "ts": "1700.0009", "thread_ts": thread_ts, "user": "U123"},
            self.integration,
            "T12345",
        )

        assert mock_capture.call_args.kwargs["properties"]["followup_invite_surface"] == expected_surface

    @parameterized.expand(
        [
            # name, files, exp_attachments, exp_images, exp_mimetypes
            ("no_files_key", None, 0, 0, []),
            ("empty_list", [], 0, 0, []),
            ("one_screenshot", [{"id": "F1", "name": "shot.png", "mimetype": "image/png"}], 1, 1, ["image/png"]),
            (
                "image_and_log",
                [
                    {"id": "F1", "name": "shot.png", "mimetype": "image/png"},
                    {"id": "F2", "name": "server.log", "mimetype": "text/plain"},
                ],
                2,
                1,
                ["image/png", "text/plain"],
            ),
            ("non_image_only", [{"id": "F1", "name": "rows.csv", "mimetype": "text/csv"}], 1, 0, ["text/csv"]),
            ("two_images_one_mimetype", [{"mimetype": "image/png"}, {"mimetype": "image/png"}], 2, 2, ["image/png"]),
            # Slack omits ``mimetype`` on some uploads; the file still counts, unlabeled.
            ("mimetype_missing", [{"id": "F1", "name": "unknown"}], 1, 0, []),
        ]
    )
    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api.resolve_posthog_user_from_event")
    def test_capture_attachment_properties(
        self, _name, files, exp_attachments, exp_images, exp_mimetypes, mock_resolve, mock_capture
    ):
        mock_resolve.return_value = self.user
        event: dict = {"channel": "C001", "ts": "1700.0001", "user": "U123"}
        if files is not None:
            event["files"] = files

        _report_slack_mention_received(event, self.integration, "T12345")

        props = mock_capture.call_args.kwargs["properties"]
        assert props["slack_attachment_count"] == exp_attachments
        assert props["slack_image_count"] == exp_images
        assert props["slack_has_image"] is (exp_images > 0)
        assert props["slack_attachment_mimetypes"] == exp_mimetypes

    @patch("products.slack_app.backend.api.posthoganalytics.capture")
    @patch("products.slack_app.backend.api.resolve_posthog_user_from_event")
    def test_capture_failure_is_swallowed(self, mock_resolve, mock_capture):
        mock_resolve.side_effect = Exception("boom")
        event = {"channel": "C001", "ts": "1700.0001", "user": "U123"}

        # Must not raise: analytics is best-effort and cannot break Slack event handling.
        _report_slack_mention_received(event, self.integration, "T12345")

        assert mock_capture.call_count == 0
