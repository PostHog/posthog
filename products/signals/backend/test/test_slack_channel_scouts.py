from django.test import SimpleTestCase

from parameterized import parameterized

from products.signals.backend.presentation.slack_channel_scouts import SlackChannelScoutCreateSerializer
from products.signals.backend.scout_harness.precheck import parse_precheck_query
from products.signals.backend.slack_channel_scouts import (
    SlackChannel,
    SlackScoutFocusError,
    SlackScoutGoal,
    build_slack_scout_definition,
)

CHANNELS = [SlackChannel(id="C01", name="bugs", table_name="slack.c01")]


class TestSlackScoutGoals(SimpleTestCase):
    @parameterized.expand(
        [
            (
                SlackScoutGoal.PROBLEMS,
                "",
                "reports the problems and requests people raise there.",
                "One message alone is rarely a report.",
                "Bug reports, errors, and broken flows",
            ),
            (
                SlackScoutGoal.HIGHLIGHTS,
                "",
                "reports the announcements, decisions, and changes people should know about.",
                "One message can be a report on its\n   own.",
                "Announcements, launches, and releases.",
            ),
            (
                SlackScoutGoal.UNANSWERED_QUESTIONS,
                "",
                "reports the questions that have no reply after 24 hours.",
                "Group the unanswered questions by topic.",
                "Questions people ask that nobody has answered",
            ),
            (
                SlackScoutGoal.CUSTOM,
                "Mentions of a competitor",
                "reports what its instructions ask it to look for.",
                "File a report only when messages match what to look for",
                "Mentions of a competitor",
            ),
        ]
    )
    def test_each_goal_writes_its_own_description_focus_and_steps(
        self, goal: SlackScoutGoal, steer: str, description_end: str, step_line: str, focus: str
    ) -> None:
        definition = build_slack_scout_definition(channels=CHANNELS, steer=steer, goal=goal)

        assert definition.description == f"Reads #bugs in Slack and {description_end}"
        assert step_line in definition.body
        assert f"## What to look for\n\n{focus}" in definition.body
        assert "Never copy Slack user ids, names, emails, or other personal details into a report." in definition.body
        assert ("One message alone is rarely a report." in definition.body) == (goal == SlackScoutGoal.PROBLEMS)
        assert ("how often, and since when" in definition.body) == (goal == SlackScoutGoal.PROBLEMS)
        parse_precheck_query(definition.precheck_query)

    @parameterized.expand([(goal,) for goal in SlackScoutGoal])
    def test_only_unanswered_questions_looks_back_past_the_last_run(self, goal: SlackScoutGoal) -> None:
        definition = build_slack_scout_definition(channels=CHANNELS, steer="Anything", goal=goal)

        assert definition.precheck_query.endswith(
            "{since} - INTERVAL 1 DAY" if goal == SlackScoutGoal.UNANSWERED_QUESTIONS else "{since}"
        )

    def test_a_custom_goal_without_a_focus_is_rejected(self) -> None:
        with self.assertRaises(SlackScoutFocusError):
            build_slack_scout_definition(channels=CHANNELS, steer="  ", goal=SlackScoutGoal.CUSTOM)

    @parameterized.expand(
        [
            ("custom_blank", {"goal": "custom", "steer": ""}, False),
            ("custom_whitespace", {"goal": "custom", "steer": "   "}, False),
            ("custom_with_focus", {"goal": "custom", "steer": "Competitor mentions"}, True),
            ("custom_with_instructions", {"goal": "custom", "steer": "", "instructions": "## What to report"}, True),
            ("preset_blank", {"goal": "highlights", "steer": ""}, True),
            ("no_goal", {}, True),
        ]
    )
    def test_create_serializer_requires_a_focus_only_for_custom(
        self, _name: str, fields: dict[str, str], valid: bool
    ) -> None:
        serializer = SlackChannelScoutCreateSerializer(
            data={
                "display_name": "Slack scout",
                "source_id": "0190a3f4-0000-0000-0000-000000000000",
                "channel_ids": ["C01"],
                **fields,
            }
        )

        assert serializer.is_valid() == valid, serializer.errors
        if valid:
            assert serializer.validated_data["goal"] == fields.get("goal", SlackScoutGoal.PROBLEMS)
        else:
            assert list(serializer.errors) == ["steer"]
