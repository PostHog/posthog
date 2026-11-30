from datetime import timedelta

import pytest
from unittest.mock import MagicMock, patch

from django.utils import timezone

from slack_sdk.errors import SlackApiError

from posthog.models.integration import Integration
from posthog.models.team import Team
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

    def test_checks_the_longest_unchecked_channels_first_and_always_reports_turned_off_ones(
        self, workspace_integration, slack
    ) -> None:
        enrolled = {"slack_workspace_id": workspace_integration.integration_id, "context_enrolled_at": timezone.now()}
        SlackChannel.objects.create(slack_channel_id="C01", context_checked_at=timezone.now(), **enrolled)
        SlackChannel.objects.create(
            slack_channel_id="C02", context_checked_at=timezone.now() - timedelta(days=1), **enrolled
        )
        SlackChannel.objects.create(slack_channel_id="C04", context_opted_out_at=timezone.now(), **enrolled)
        organization_id = workspace_integration.team.organization_id

        with patch(f"{MODULE}.MAX_CHANNELS_PER_WORKSPACE", 1):
            nights = [
                {channel.slack_channel_id for channel in sync_context_channels(organization_id)} for _ in range(2)
            ]
        with patch(f"{MODULE}.SYNC_BUDGET_SECONDS", 0):
            out_of_time = {channel.slack_channel_id for channel in sync_context_channels(organization_id)}

        assert nights == [{"C02", "C04"}, {"C01", "C04"}]
        assert out_of_time == {"C04"}

    def test_reads_through_the_oldest_integration_that_may_read_the_channel(self, workspace_integration, slack) -> None:
        newer_team = Team.objects.create(organization=workspace_integration.team.organization, name="Newer")
        newer = Integration.objects.create(
            team=newer_team,
            kind="slack",
            integration_id=workspace_integration.integration_id,
            sensitive_config={"access_token": "xoxb-newer"},
        )
        SlackChannel.objects.create(
            slack_workspace_id=workspace_integration.integration_id,
            slack_channel_id="C01",
            context_enrolled_at=timezone.now(),
        )

        with patch(f"{MODULE}.is_slack_app_channel_context_enabled", side_effect=lambda row: row.id == newer.id):
            channels = sync_context_channels(workspace_integration.team.organization_id)

        assert [channel.team_id for channel in channels] == [newer_team.id]
