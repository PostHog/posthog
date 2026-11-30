from datetime import timedelta

import pytest
from unittest.mock import patch

from django.utils import timezone

from products.slack_app.backend.models import SlackChannel
from products.slack_app.backend.services.channel_context import DESCRIPTION_MAX_AGE, channel_context_for_prompt

MODULE = "products.slack_app.backend.services.channel_context"


@pytest.fixture
def described_channel(workspace_integration):
    return SlackChannel.objects.create(
        slack_workspace_id=workspace_integration.integration_id,
        slack_channel_id="C01",
        purpose="Session replay work",
        topic="Owned by <!subteam^S01|@team-replay>",
        owner_groups=[{"id": "S01", "handle": "team-replay"}, {"id": "S02", "handle": ""}],
    )


@pytest.mark.django_db
class TestChannelContextForPrompt:
    @pytest.mark.parametrize(
        "flag_on,channel,age,page,expected_lines",
        [
            (True, "C01", timedelta(0), None, ["- Purpose: Session replay work", "- Owner groups: @team-replay"]),
            (True, "C01", timedelta(0), "Replay owns\nrecordings.", ["    Replay owns", "    recordings."]),
            (True, "C01", DESCRIPTION_MAX_AGE + timedelta(days=1), None, None),
            (False, "C01", timedelta(0), None, None),
            (True, "D01", timedelta(0), None, None),
        ],
    )
    def test_gives_a_fresh_description_and_the_wiki_page_only_where_enabled(
        self, workspace_integration, described_channel, flag_on, channel, age, page, expected_lines
    ) -> None:
        SlackChannel.objects.filter(id=described_channel.id).update(updated_at=timezone.now() - age)

        with (
            patch(f"{MODULE}.is_slack_app_channel_context_prompt_enabled", return_value=flag_on),
            patch(f"{MODULE}.context_layer_facade.slack_channel_page_text", return_value=page),
        ):
            context = channel_context_for_prompt(workspace_integration, channel)

        if expected_lines is None:
            assert context is None
        else:
            assert context is not None
            assert all(line in context.splitlines() for line in expected_lines)
            assert "S02" not in context

    def test_a_failed_wiki_read_leaves_the_context_out_instead_of_failing_the_task(
        self, workspace_integration, described_channel
    ) -> None:
        with (
            patch(f"{MODULE}.is_slack_app_channel_context_prompt_enabled", return_value=True),
            patch(f"{MODULE}.context_layer_facade.slack_channel_page_text", side_effect=TimeoutError),
        ):
            assert channel_context_for_prompt(workspace_integration, "C01") is None
