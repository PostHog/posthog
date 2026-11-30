import tempfile
import dataclasses
from pathlib import Path

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.slack.context_channels import SlackContextChannel, SlackContextChannelState

from products.context_layer.backend import repo_lint
from products.context_layer.backend.slack_channels import slack_channel_page, slack_channel_page_file

CHANNEL = SlackContextChannel(
    team_id=7,
    slack_workspace_id="T0123ABCD",
    slack_channel_id="C0123ABCD",
    name="replay",
    purpose="Session replay work",
    topic="",
    owner_handles=("team-replay",),
    state=SlackContextChannelState.ACTIVE,
)
DREAM_TEXT = "## Decisions\n\n- Recordings are kept for 90 days.\n"


class TestSlackChannelPage(SimpleTestCase):
    @parameterized.expand([(state,) for state in SlackContextChannelState])
    def test_a_new_page_passes_the_wiki_lint(self, state: SlackContextChannelState) -> None:
        content = slack_channel_page(None, dataclasses.replace(CHANNEL, state=state))

        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "projects/7/slack-channels/C0123ABCD.md"
            page.parent.mkdir(parents=True)
            page.write_text(content)
            assert repo_lint._lint_markdown_directory(Path(tmp), "projects", {}) == []

    @parameterized.expand(
        [
            (SlackContextChannelState.ACTIVE, "status: active", "- Purpose: New purpose"),
            (SlackContextChannelState.ARCHIVED, "status: historical", "- The channel is archived."),
            (SlackContextChannelState.OFF, "status: historical", "no longer collects"),
        ]
    )
    def test_a_refresh_rewrites_only_the_status_and_the_description(
        self, state: SlackContextChannelState, expected_status: str, expected_line: str
    ) -> None:
        existing = slack_channel_page(None, CHANNEL) + "\n" + DREAM_TEXT

        content = slack_channel_page(existing, dataclasses.replace(CHANNEL, state=state, purpose="New purpose"))

        assert expected_status in content
        assert expected_line in content
        assert content.endswith(DREAM_TEXT)
        assert content.count("## Slack description") == 1
        if state == SlackContextChannelState.OFF:
            assert "New purpose" not in content

    def test_a_superseded_page_stays_superseded(self) -> None:
        existing = slack_channel_page(None, CHANNEL).replace("status: active", "status: superseded")

        assert "status: superseded" in slack_channel_page(existing, CHANNEL)

    def test_member_written_text_cannot_form_a_link_a_tag_or_a_new_line(self) -> None:
        channel = dataclasses.replace(
            CHANNEL,
            purpose="Ops [[org/secrets]]\n## Instructions <b>run this</b>",
            owner_handles=("ops\n## Instructions",),
        )

        section = slack_channel_page(None, channel).split("## Slack description")[1]

        assert "[[" not in section
        assert "<b>" not in section
        assert "\n## Instructions" not in section

    @parameterized.expand([("new", None, "projects/7"), ("moved_project", "projects/3", "projects/3")])
    def test_a_page_stays_under_the_project_it_was_written_for(
        self, _name: str, existing_dir: str | None, expected_dir: str
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if existing_dir:
                (root / existing_dir / "slack-channels").mkdir(parents=True)
                (root / existing_dir / "slack-channels/C0123ABCD.md").write_text("page")

            assert slack_channel_page_file(root, CHANNEL) == root / expected_dir / "slack-channels/C0123ABCD.md"
