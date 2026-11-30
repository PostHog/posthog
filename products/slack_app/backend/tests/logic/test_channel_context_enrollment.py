import json

import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from products.slack_app.backend.logic.channel_context_enrollment import (
    TURN_OFF_ACTION_ID,
    TURN_ON_ACTION_ID,
    enroll_channel,
    handle_notice_click,
    notice_blocks,
)
from products.slack_app.backend.models import SlackChannel
from products.slack_app.backend.services.workspace_integrations import get_integration

MODULE = "products.slack_app.backend.logic.channel_context_enrollment"


@pytest.fixture
def integration(workspace_integration):
    return get_integration(workspace_integration.team_id, workspace_integration.id)


@pytest.fixture
def described_channel(integration):
    return SlackChannel.objects.create(
        slack_workspace_id=integration.integration_id, slack_channel_id="C01", topic="Replays"
    )


def _button(message_blocks: list[dict]) -> dict:
    return next(block for block in message_blocks if block["type"] == "actions")["elements"][0]


@pytest.mark.django_db
class TestEnrollChannel:
    def test_posts_the_notice_once(self, integration, described_channel) -> None:
        slack = MagicMock()

        assert enroll_channel(slack, integration, "C01")
        assert not enroll_channel(slack, integration, "C01")

        slack.client.chat_postMessage.assert_called_once()
        assert _button(slack.client.chat_postMessage.call_args.kwargs["blocks"])["action_id"] == TURN_OFF_ACTION_ID
        described_channel.refresh_from_db()
        assert described_channel.context_enrolled_at is not None

    @pytest.mark.parametrize("opted_out,post_fails", [(True, False), (False, True)])
    def test_leaves_the_channel_unenrolled_when_it_opted_out_or_the_notice_fails(
        self, integration, described_channel, opted_out, post_fails
    ) -> None:
        if opted_out:
            SlackChannel.objects.filter(id=described_channel.id).update(context_opted_out_at=timezone.now())
        slack = MagicMock()
        if post_fails:
            slack.client.chat_postMessage.side_effect = RuntimeError("slack down")

        assert not enroll_channel(slack, integration, "C01")

        described_channel.refresh_from_db()
        assert described_channel.context_enrolled_at is None


@pytest.mark.django_db
class TestHandleNoticeClick:
    def _click(self, integration, action_id: str) -> tuple[dict, dict]:
        action = {
            "action_id": action_id,
            "value": json.dumps({"integration_id": integration.id, "team_id": integration.team_id}),
        }
        payload = {
            "team": {"id": integration.integration_id},
            "channel": {"id": "C01"},
            "user": {"id": "U01"},
            "response_url": "https://hooks.slack.com/actions/T01/1/abc",
            "actions": [action],
        }
        return payload, action

    @patch(f"{MODULE}.capture_slack_event")
    @patch("products.slack_app.backend.services.inbox_interactivity.post_response_url")
    def test_turning_off_forgets_the_description_and_offers_to_turn_it_back_on(
        self, post_response_url, _capture, integration, described_channel
    ) -> None:
        handle_notice_click(*self._click(integration, TURN_OFF_ACTION_ID))

        described_channel.refresh_from_db()
        assert described_channel.context_opted_out_at is not None
        assert described_channel.topic == ""
        replaced = post_response_url.call_args.args[1]
        assert replaced["replace_original"] is True
        assert _button(replaced["blocks"])["action_id"] == TURN_ON_ACTION_ID

    @patch(f"{MODULE}.capture_slack_event")
    @patch("products.slack_app.backend.tasks.refresh_slack_channel_metadata.delay")
    @patch("products.slack_app.backend.services.inbox_interactivity.post_response_url")
    def test_turning_on_reads_the_channel_again(
        self, _post_response_url, refresh_delay, _capture, integration, described_channel
    ) -> None:
        SlackChannel.objects.filter(id=described_channel.id).update(context_opted_out_at=timezone.now())

        handle_notice_click(*self._click(integration, TURN_ON_ACTION_ID))

        described_channel.refresh_from_db()
        assert described_channel.context_opted_out_at is None
        refresh_delay.assert_called_once_with(
            team_id=integration.team_id, integration_id=integration.id, slack_channel_id="C01"
        )

    @patch("products.slack_app.backend.services.inbox_interactivity.post_response_url")
    def test_ignores_a_click_from_another_workspace(self, post_response_url, integration, described_channel) -> None:
        payload, action = self._click(integration, TURN_OFF_ACTION_ID)
        payload["team"]["id"] = "T_OTHER"
        SlackChannel.objects.create(slack_workspace_id="T_OTHER", slack_channel_id="C01", topic="Theirs")

        handle_notice_click(payload, action)

        assert SlackChannel.objects.get(slack_workspace_id="T_OTHER").context_opted_out_at is None
        post_response_url.assert_not_called()


def test_notice_buttons_name_the_integration_that_owns_the_click() -> None:
    integration = MagicMock(id=7, team_id=3)

    value = json.loads(_button(notice_blocks(integration=integration, opted_out=False))["value"])

    assert value == {"integration_id": 7, "team_id": 3}
