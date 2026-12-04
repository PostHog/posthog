from datetime import timedelta

import pytest
from unittest.mock import patch

from django.utils import timezone

from products.slack_app.backend.logic.channel_context import DESCRIPTION_MAX_AGE, channel_context_for_prompt
from products.slack_app.backend.models import SlackChannel

MODULE = "products.slack_app.backend.logic.channel_context"


@pytest.fixture
def described_channel(workspace_integration):
    return SlackChannel.objects.create(
        slack_workspace_id=workspace_integration.integration_id,
        slack_channel_id="C01",
        purpose="Session replay\nwork",
        topic="Owned by <!subteam^S01|@team-replay>",
        owner_groups=[{"id": "S01", "handle": "team-\nreplay"}, {"id": "S02", "handle": ""}],
        description_refreshed_at=timezone.now(),
        context_enrolled_at=timezone.now(),
    )


@pytest.mark.django_db
class TestChannelContextForPrompt:
    @pytest.mark.parametrize(
        "flag_on,channel,age,expected_lines",
        [
            (True, "C01", timedelta(0), ["- Purpose: Session replay work", "- Owner groups: @team- replay"]),
            (True, "C01", DESCRIPTION_MAX_AGE + timedelta(days=1), None),
            (False, "C01", timedelta(0), None),
            (True, "D01", timedelta(0), None),
        ],
    )
    def test_gives_a_fresh_description_only_where_enabled(
        self, workspace_integration, described_channel, flag_on, channel, age, expected_lines
    ) -> None:
        # The row itself was saved just now, as a channel approval would, so only the description's own age counts.
        SlackChannel.objects.filter(id=described_channel.id).update(
            description_refreshed_at=timezone.now() - age, updated_at=timezone.now()
        )

        with patch(f"{MODULE}.is_slack_app_channel_context_prompt_enabled", return_value=flag_on):
            context = channel_context_for_prompt(workspace_integration, channel)

        if expected_lines is None:
            assert context is None
        else:
            assert context is not None
            assert all(line in context.splitlines() for line in expected_lines)
            assert "S02" not in context

    @pytest.mark.parametrize(
        "change", [{"context_enrolled_at": None}, {"context_opted_out_at": timezone.now()}], ids=["no_notice", "off"]
    )
    def test_leaves_out_a_channel_that_got_no_notice_or_turned_the_notes_off(
        self, workspace_integration, described_channel, change
    ) -> None:
        SlackChannel.objects.filter(id=described_channel.id).update(**change)

        with patch(f"{MODULE}.is_slack_app_channel_context_prompt_enabled", return_value=True):
            assert channel_context_for_prompt(workspace_integration, "C01") is None

    def test_a_failed_read_leaves_the_context_out_instead_of_failing_the_task(
        self, workspace_integration, described_channel
    ) -> None:
        with patch(f"{MODULE}.is_slack_app_channel_context_prompt_enabled", side_effect=TimeoutError):
            assert channel_context_for_prompt(workspace_integration, "C01") is None
