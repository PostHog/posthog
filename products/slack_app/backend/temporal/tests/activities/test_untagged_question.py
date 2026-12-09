from typing import Any

from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from parameterized import parameterized

from posthog.llm.system_one import NoulAnswer, RefusalAnswer, SystemOneResult
from posthog.models.integration import Integration
from posthog.models.organization import Organization
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.api import (
    UNTAGGED_QUESTION_ACTION_DISMISS,
    UNTAGGED_QUESTION_ACTION_RUN,
    UNTAGGED_QUESTION_ACTION_TURN_OFF,
    _post_untagged_question_prompt,
    claim_message_handled,
)
from products.slack_app.backend.models import (
    SlackChannelSettings,
    SlackSettings,
    SlackUserProfileCache,
    UntaggedFollowupMode,
)
from products.slack_app.backend.temporal.activities.untagged_question import (
    ANSWERABLE_QUESTION_ID,
    IN_SCOPE_QUESTION_ID,
    UntaggedQuestionVerdict,
    classify_untagged_question,
    classify_untagged_question_activity,
    request_untagged_question_confirmation_activity,
)
from products.slack_app.backend.temporal.types import PostHogCodeSlackMentionWorkflowInputs

MODULE = "products.slack_app.backend.temporal.activities.untagged_question"


def _result(in_scope: Any, answerable: Any) -> SystemOneResult:
    return SystemOneResult(
        model="jev", answers={IN_SCOPE_QUESTION_ID: in_scope, ANSWERABLE_QUESTION_ID: answerable}, input_tokens=None
    )


class TestClassifyUntaggedQuestion(SimpleTestCase):
    @parameterized.expand(
        [
            ("both confident", NoulAnswer(probability=0.97), NoulAnswer(probability=0.91), True),
            ("a question PostHog cannot answer", NoulAnswer(probability=0.97), NoulAnswer(probability=0.6), False),
            ("a data question below the scope bar", NoulAnswer(probability=0.97), NoulAnswer(probability=0.75), True),
            ("answerable but out of scope", NoulAnswer(probability=0.5), NoulAnswer(probability=0.95), False),
            ("a refusal", NoulAnswer(probability=0.99), RefusalAnswer(), None),
        ]
    )
    def test_both_judgments_must_clear_their_thresholds(self, _name, in_scope, answerable, expected):
        client = MagicMock()
        client.decide.return_value = _result(in_scope, answerable)
        with patch(f"{MODULE}.build_system_one_client", return_value=client):
            verdict = classify_untagged_question(
                "How many people signed up last week?",
                team_id=1,
                distinct_id="user-1",
                task_instructions="Pick up papercuts and open a draft PR.",
            )

        assert (verdict.answerable if verdict else None) == expected
        # The message and the channel's instructions travel as state, never inside the question instructions.
        assert client.decide.call_args.kwargs["state"] == {
            "message": "How many people signed up last week?",
            "task_instructions": "Pick up papercuts and open a draft PR.",
        }
        instructions = [question.instructions for question in client.decide.call_args.kwargs["questions"].values()]
        assert not any("papercuts" in text or "draft PR" in text for text in instructions)


class TestRequestUntaggedQuestionConfirmation(TestCase):
    def setUp(self):
        cache.clear()
        self.organization = Organization.objects.create(name="Org")
        team = Team.objects.create(organization=self.organization, name="Team")
        self.user = User.objects.create(email="alice@example.com", distinct_id="user-1")
        self.integration = Integration.objects.create(
            team=team, kind="slack", integration_id="T_WS", sensitive_config={"access_token": "xoxb"}
        )
        self.inputs = PostHogCodeSlackMentionWorkflowInputs(
            event={"type": "message", "channel": "C1", "user": "U_ALICE", "ts": "1.0", "text": "how many signups?"},
            integration_id=self.integration.id,
            slack_team_id="T_WS",
            user_id=self.user.id,
            untagged_question=True,
        )

    @parameterized.expand(
        [
            (
                "auto answers",
                UntaggedFollowupMode.AUTO,
                False,
                False,
                ["slack app unprompted answer started automatically"],
            ),
            ("never stays quiet", UntaggedFollowupMode.NEVER, True, False, []),
            ("ask offers privately", UntaggedFollowupMode.ASK, True, True, []),
            ("unset offers privately", None, True, True, []),
            ("channel never beats the authors auto", UntaggedFollowupMode.AUTO, True, False, [], "never", True),
            ("channel ask makes the authors auto ask first", UntaggedFollowupMode.AUTO, True, True, [], "ask", True),
            ("channel ask replaces the authors never", UntaggedFollowupMode.NEVER, True, True, [], "ask", True),
            (
                "channel auto replaces the authors never and tells them",
                UntaggedFollowupMode.NEVER,
                False,
                False,
                ["slack app unprompted answer started automatically", "slack app channel mode override noticed"],
                "auto",
                True,
            ),
            (
                "channel auto replaces the authors ask first and tells them",
                UntaggedFollowupMode.ASK,
                False,
                False,
                ["slack app unprompted answer started automatically", "slack app channel mode override noticed"],
                "auto",
                True,
            ),
            (
                "channel auto answers an author who never picked",
                None,
                False,
                False,
                ["slack app unprompted answer started automatically"],
                "auto",
                True,
            ),
            (
                "channel auto beats the workspace never for an author who never picked",
                None,
                False,
                False,
                ["slack app unprompted answer started automatically"],
                "auto",
                True,
                UntaggedFollowupMode.NEVER,
            ),
            (
                "channel ask replaces the workspace never",
                None,
                True,
                True,
                [],
                "ask",
                True,
                UntaggedFollowupMode.NEVER,
            ),
            (
                "channel mode ignored with the flag off",
                UntaggedFollowupMode.AUTO,
                False,
                False,
                ["slack app unprompted answer started automatically"],
                "never",
                False,
            ),
        ]
    )
    def test_the_authors_mode_decides(
        self,
        _name,
        user_mode,
        expect_stop,
        expect_prompt,
        expect_events,
        channel_mode=None,
        flag_on=False,
        workspace_mode=None,
    ):
        if workspace_mode is not None:
            SlackSettings.objects.create(
                slack_workspace_id="T_WS", slack_user_id=None, untagged_question_mode=workspace_mode
            )
        if user_mode is not None:
            SlackSettings.objects.create(
                slack_workspace_id="T_WS", slack_user_id="U_ALICE", untagged_question_mode=user_mode
            )
        if channel_mode is not None:
            SlackChannelSettings.objects.create(
                slack_workspace_id="T_WS",
                slack_channel_id="C1",
                organization=self.organization,
                untagged_question_mode=channel_mode,
            )
        with (
            patch("posthoganalytics.feature_enabled", return_value=flag_on),
            patch("products.slack_app.backend.api._post_untagged_question_prompt", return_value=True) as mock_prompt,
            patch(f"{MODULE}.channel_is_ext_shared", return_value=False),
            patch(f"{MODULE}.post_slack_ephemeral"),
            patch("products.slack_app.backend.analytics.ph_background_capture") as capture_factory,
        ):
            stop = request_untagged_question_confirmation_activity(self.inputs)

        assert stop is expect_stop
        assert mock_prompt.called is expect_prompt
        assert [c.kwargs["event"] for c in capture_factory.return_value.call_args_list] == expect_events

    def test_the_override_notice_reaches_an_author_once_and_retries_after_a_failure(self):
        SlackSettings.objects.create(
            slack_workspace_id="T_WS", slack_user_id="U_ALICE", untagged_question_mode=UntaggedFollowupMode.NEVER
        )
        SlackChannelSettings.objects.create(
            slack_workspace_id="T_WS",
            slack_channel_id="C1",
            organization=self.organization,
            untagged_question_mode="auto",
        )
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch(f"{MODULE}.channel_is_ext_shared", return_value=False),
            patch(f"{MODULE}.post_slack_ephemeral", side_effect=[RuntimeError("slack down"), None]) as mock_ephemeral,
        ):
            for _ in range(3):
                request_untagged_question_confirmation_activity(self.inputs)

        # The first post fails, the second one lands, and the third answer sends nothing.
        assert [(c.kwargs["channel"], c.kwargs["user"]) for c in mock_ephemeral.call_args_list] == [
            ("C1", "U_ALICE"),
            ("C1", "U_ALICE"),
        ]

    @parameterized.expand([("privacy mode on", True), ("privacy mode off", False)])
    def test_the_classifier_reads_the_channels_task_instructions(self, _name, privacy_mode):
        SlackChannelSettings.objects.create(
            slack_workspace_id="T_WS",
            slack_channel_id="C1",
            organization=self.organization,
            task_instructions="Open a draft PR for each report.",
        )
        client = MagicMock()
        client.decide.return_value = _result(NoulAnswer(probability=0.1), NoulAnswer(probability=0.1))
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch(f"{MODULE}.build_system_one_client", return_value=client) as build_client,
            patch("ee.hogai.utils.feature_flags.is_privacy_mode_enabled", return_value=privacy_mode),
        ):
            assert classify_untagged_question_activity(self.inputs) is False

        assert client.decide.call_args.kwargs["state"]["task_instructions"] == "Open a draft PR for each report."
        # With privacy mode the gateway keeps no copy of the message or the instructions.
        assert build_client.call_args.kwargs["privacy_mode"] is privacy_mode

    def _classify_tagged_post(self, text: str, slack_web_client: MagicMock) -> MagicMock:
        slack_web_client.users_info.side_effect = RuntimeError("ratelimited")
        for slack_user_id, display_name, is_bot in [("U0OTHERAPP", "Other agent", True), ("U0SAM", "Sam", False)]:
            SlackUserProfileCache.objects.create(
                integration=self.integration,
                slack_user_id=slack_user_id,
                display_name=display_name,
                is_bot=is_bot,
                refreshed_at=timezone.now(),
            )
        self.inputs.event["text"] = text
        client = MagicMock()
        client.decide.return_value = _result(NoulAnswer(probability=0.1), NoulAnswer(probability=0.1))
        with (
            patch("posthoganalytics.feature_enabled", return_value=True),
            patch(
                "products.slack_app.backend.services.slack_user_info.get_cached_bot_user_id", return_value="U0OURBOT"
            ),
            patch(f"{MODULE}.build_system_one_client", return_value=client),
            patch("ee.hogai.utils.feature_flags.is_privacy_mode_enabled", return_value=False),
        ):
            assert classify_untagged_question_activity(self.inputs) is False
        return client

    @patch("posthog.models.integration.slack.WebClient")
    def test_a_post_that_tags_another_app_never_reaches_the_classifier(self, mock_webclient_class):
        client = self._classify_tagged_post(
            "<@U0OTHERAPP> how many people signed up last week?", mock_webclient_class.return_value
        )

        client.decide.assert_not_called()
        assert mock_webclient_class.return_value.users_info.call_count == 0

    @parameterized.expand(
        [
            (
                "a person in the profile cache",
                "<@U0SAM> how many people signed up last week?",
                "<@U0SAM|Sam> how many people signed up last week?",
                0,
            ),
            (
                "a person Slack cannot look up",
                "<@U0GONE> how many people signed up last week?",
                "<@U0GONE|Unknown> how many people signed up last week?",
                1,
            ),
        ]
    )
    @patch("posthog.models.integration.slack.WebClient")
    def test_the_classifier_reads_a_tagged_person_by_name(
        self, _name, text, expected_message, expected_slack_lookups, mock_webclient_class
    ):
        client = self._classify_tagged_post(text, mock_webclient_class.return_value)

        assert client.decide.call_args.kwargs["state"]["message"] == expected_message
        assert mock_webclient_class.return_value.users_info.call_count == expected_slack_lookups

    @parameterized.expand(
        [
            ("each author decides", None, True),
            ("the channel decides", "ask", False),
        ]
    )
    def test_the_offer_has_a_turn_off_button_only_where_it_works(self, _name, channel_mode, expect_turn_off):
        if channel_mode is not None:
            SlackChannelSettings.objects.create(
                slack_workspace_id="T_WS",
                slack_channel_id="C1",
                organization=self.organization,
                untagged_question_mode=channel_mode,
            )
        slack = MagicMock()
        with patch("posthoganalytics.feature_enabled", return_value=True):
            assert _post_untagged_question_prompt(slack, self.integration, self.inputs.event) is True

        blocks = slack.client.chat_postEphemeral.call_args.kwargs["blocks"]
        action_ids = [
            element["action_id"] for block in blocks if block["type"] == "actions" for element in block["elements"]
        ]
        expected = [UNTAGGED_QUESTION_ACTION_RUN, UNTAGGED_QUESTION_ACTION_DISMISS]
        assert action_ids == ([*expected, UNTAGGED_QUESTION_ACTION_TURN_OFF] if expect_turn_off else expected)

    def test_auto_stays_quiet_in_a_channel_shared_since_the_webhook(self):
        SlackSettings.objects.create(
            slack_workspace_id="T_WS", slack_user_id="U_ALICE", untagged_question_mode=UntaggedFollowupMode.AUTO
        )
        with patch(f"{MODULE}.channel_is_ext_shared", return_value=True):
            assert request_untagged_question_confirmation_activity(self.inputs) is True

    @parameterized.expand(
        [
            ("first to claim", None, True),
            ("an edited mention claimed it first", "edited_mention", False),
            # A retry after a crash between the claim and its recorded result keeps the message.
            ("its own earlier attempt claimed it", "untagged_question:run-1", True),
        ]
    )
    def test_an_answerable_question_runs_only_when_it_claims_the_message(self, _name, claimed_by, expected):
        if claimed_by is not None:
            claim_message_handled("T_WS", self.inputs.event, claimed_by)
        verdict = UntaggedQuestionVerdict(in_scope=0.99, answerable_by_posthog=0.99)
        info = MagicMock(workflow_run_id="run-1")
        with (
            patch(f"{MODULE}.classify_untagged_question", return_value=verdict),
            patch(f"{MODULE}.activity.info", return_value=info),
        ):
            assert classify_untagged_question_activity(self.inputs) is expected
