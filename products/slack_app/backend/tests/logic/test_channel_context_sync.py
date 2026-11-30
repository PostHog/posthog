import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from slack_sdk.errors import SlackApiError

from posthog.slack.context_channels import SlackContextChannelState

from products.slack_app.backend.logic.channel_context_sync import sync_context_channels
from products.slack_app.backend.models import SlackChannel

MODULE = "products.slack_app.backend.logic.channel_context_sync"

SLACK_ANSWERS = {
    "C01": {"is_channel": True, "name": "replay", "purpose": {"value": "Session replay work"}},
    "C02": {"is_channel": True, "name": "old-launch", "is_archived": True},
    "C03": {"is_channel": True, "name": "deals", "is_private": True},
}


def _conversations_info(channel: str) -> dict:
    if channel not in SLACK_ANSWERS:
        raise SlackApiError("ratelimited", response={"ok": False, "error": "ratelimited"})
    return {"channel": SLACK_ANSWERS[channel]}


@pytest.mark.django_db
class TestSyncContextChannels:
    @pytest.fixture
    def slack(self):
        slack = MagicMock()
        slack.client.conversations_info.side_effect = _conversations_info
        slack.missing_scopes.return_value = frozenset()
        with (
            patch(f"{MODULE}.SlackIntegration", return_value=slack),
            patch(f"{MODULE}.is_slack_app_channel_context_enabled", return_value=True),
        ):
            yield slack

    def test_reports_each_enrolled_channel_as_slack_describes_it_now(self, workspace_integration, slack) -> None:
        enrolled = {"slack_workspace_id": workspace_integration.integration_id, "context_enrolled_at": timezone.now()}
        for channel_id in ("C01", "C02", "C03", "C05"):
            SlackChannel.objects.create(slack_channel_id=channel_id, topic="Old topic", **enrolled)
        SlackChannel.objects.create(slack_channel_id="C04", context_opted_out_at=timezone.now(), **enrolled)
        SlackChannel.objects.create(slack_workspace_id=workspace_integration.integration_id, slack_channel_id="C06")

        channels = {
            channel.slack_channel_id: channel
            for channel in sync_context_channels(workspace_integration.team.organization_id)
        }

        # C05 is rate limited, so its page keeps what it had. C06 never posted its notice.
        assert {channel_id: channel.state for channel_id, channel in channels.items()} == {
            "C01": SlackContextChannelState.ACTIVE,
            "C02": SlackContextChannelState.ARCHIVED,
            "C03": SlackContextChannelState.OFF,
            "C04": SlackContextChannelState.OFF,
        }
        assert (channels["C01"].name, channels["C01"].purpose) == ("replay", "Session replay work")
        assert (channels["C03"].purpose, channels["C03"].topic) == ("", "")
        assert channels["C04"].name == ""
        asked = {call.kwargs["channel"] for call in slack.client.conversations_info.call_args_list}
        assert "C04" not in asked

    def test_finds_nothing_where_the_workspace_flag_is_off(self, workspace_integration, slack) -> None:
        SlackChannel.objects.create(
            slack_workspace_id=workspace_integration.integration_id,
            slack_channel_id="C01",
            context_enrolled_at=timezone.now(),
        )

        with patch(f"{MODULE}.is_slack_app_channel_context_enabled", return_value=False):
            assert sync_context_channels(workspace_integration.team.organization_id) == ()
