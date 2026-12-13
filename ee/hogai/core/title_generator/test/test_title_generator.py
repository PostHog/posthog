from posthog.test.base import BaseTest
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from langchain_core.messages import AIMessage as LangchainAIMessage
from langchain_core.runnables import RunnableLambda
from parameterized import parameterized

from posthog.schema import HumanMessage

from products.posthog_ai.backend.models.assistant import Conversation

from ee.hogai.core.title_generator.nodes import TitleAndTopic, TitleGeneratorNode, strip_foreign_script_suffix
from ee.hogai.utils.tests import FakeChatOpenAI
from ee.hogai.utils.types import AssistantState
from ee.hogai.utils.types.base import ConversationTitleAction


def _raise(_):
    raise RuntimeError("boom")


class TestTitleGenerator(BaseTest):
    def setUp(self):
        super().setUp()
        self.conversation = Conversation.objects.create(user=self.user, team=self.team)

    @parameterized.expand(
        [
            ("plain", "Test title", "Test title"),
            ("stray_foreign_word", "Test title отчёт", "Test title"),
        ]
    )
    def test_saves_a_title(self, _name, model_output, expected_title):
        with patch(
            "ee.hogai.core.title_generator.nodes.TitleGeneratorNode._model",
            return_value=FakeChatOpenAI(responses=[LangchainAIMessage(content=model_output)]),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            new_state = node.run(
                AssistantState(messages=[HumanMessage(content="Test Message")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
            self.assertIsNone(new_state)
            # Refresh from DB to ensure we get latest value
            self.conversation.refresh_from_db()
            self.assertEqual(self.conversation.title, expected_title)

    def test_saves_a_long_title_truncated(self):
        """Test that if a title over our length is generated, it is truncated on save, without error."""
        with patch(
            "ee.hogai.core.title_generator.nodes.TitleGeneratorNode._model",
            return_value=FakeChatOpenAI(responses=[LangchainAIMessage(content=("Long " + "long " * 99).strip())]),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            new_state = node.run(
                AssistantState(messages=[HumanMessage(content="Test Message")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
            self.assertIsNone(new_state)
            # Refresh from DB to ensure we get latest value
            self.conversation.refresh_from_db()
            self.assertEqual(
                self.conversation.title,
                "Long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long long",
            )

    def test_title_already_set_should_stay_the_same(self):
        """Test that existing conversation titles are not overwritten."""
        self.conversation.title = "Existing Title"
        self.conversation.save()

        with patch(
            "ee.hogai.core.title_generator.nodes.TitleGeneratorNode._model",
            return_value=FakeChatOpenAI(responses=[LangchainAIMessage(content="New Title")]),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            new_state = node.run(
                AssistantState(messages=[HumanMessage(content="Test Message")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
            self.assertIsNone(new_state)
            # Refresh from DB to ensure we get latest value
            self.conversation.refresh_from_db()
            self.assertEqual(self.conversation.title, "Existing Title")

    def test_two_messages_in_conversation_no_title_should_set_title(self):
        """Test that a title is generated when there are multiple messages in the conversation."""
        mock_model = FakeChatOpenAI(responses=[LangchainAIMessage(content="Conversation title")])

        with patch.object(TitleGeneratorNode, "_model", new=Mock(return_value=mock_model)):
            node = TitleGeneratorNode(self.team, self.user)
            new_state = node.run(
                AssistantState(
                    messages=[
                        HumanMessage(content="First message"),
                        HumanMessage(content="Second message"),
                    ]
                ),
                {"configurable": {"thread_id": self.conversation.id}},
            )
            self.assertIsNone(new_state)
            # Refresh from DB to ensure we get latest value
            self.conversation.refresh_from_db()
            self.assertEqual(self.conversation.title, "Conversation title")

    def test_no_messages_should_skip(self):
        """Test that title generation is skipped when there are no messages in the conversation."""
        node = TitleGeneratorNode(self.team, self.user)
        new_state = node.run(
            AssistantState(messages=[]),
            {"configurable": {"thread_id": self.conversation.id}},
        )
        self.assertIsNone(new_state)
        # Refresh from DB to ensure we get latest value
        self.conversation.refresh_from_db()
        self.assertIsNone(self.conversation.title)

    def test_emits_conversation_title_action_to_stream_writer(self):
        written = []
        mock_writer = Mock(side_effect=lambda action: written.append(action))

        with (
            patch(
                "ee.hogai.core.title_generator.nodes.TitleGeneratorNode._model",
                return_value=FakeChatOpenAI(responses=[LangchainAIMessage(content="Stream title")]),
            ),
            patch("ee.hogai.core.title_generator.nodes.get_stream_writer", return_value=mock_writer),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            node.run(
                AssistantState(messages=[HumanMessage(content="Test Message")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )

        self.assertEqual(len(written), 1)
        action = written[0]
        self.assertIsInstance(action, ConversationTitleAction)
        self.assertEqual(action.title, "Stream title")

    def test_does_not_raise_when_stream_writer_unavailable(self):
        with (
            patch(
                "ee.hogai.core.title_generator.nodes.TitleGeneratorNode._model",
                return_value=FakeChatOpenAI(responses=[LangchainAIMessage(content="Some title")]),
            ),
            patch(
                "ee.hogai.core.title_generator.nodes.get_stream_writer",
                side_effect=RuntimeError("Not in streaming context"),
            ),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            # Should not raise
            result = node.run(
                AssistantState(messages=[HumanMessage(content="Test Message")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )

        self.assertIsNone(result)
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, "Some title")

    def test_classifies_topic_when_flag_enabled(self):
        fake = RunnableLambda(lambda _: TitleAndTopic(title="Traffic last week", topic="web_analytics"))
        with (
            patch("ee.hogai.core.title_generator.nodes.has_conversation_topic_feature_flag", return_value=True),
            patch.object(TitleGeneratorNode, "_topic_model", new=fake),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            node.run(
                AssistantState(messages=[HumanMessage(content="How many people visited my site?")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, "Traffic last week")
        self.assertEqual(self.conversation.topic, "web_analytics")

    def test_does_not_classify_topic_when_flag_disabled(self):
        with (
            patch("ee.hogai.core.title_generator.nodes.has_conversation_topic_feature_flag", return_value=False),
            patch.object(
                TitleGeneratorNode,
                "_model",
                new=RunnableLambda(lambda _: LangchainAIMessage(content="Plain title")),
            ),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            node.run(
                AssistantState(messages=[HumanMessage(content="How many people visited my site?")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, "Plain title")
        self.assertIsNone(self.conversation.topic)

    def test_emits_topic_in_conversation_title_action(self):
        written = []
        mock_writer = Mock(side_effect=lambda action: written.append(action))
        fake = RunnableLambda(lambda _: TitleAndTopic(title="Survey responses", topic="surveys"))
        with (
            patch("ee.hogai.core.title_generator.nodes.has_conversation_topic_feature_flag", return_value=True),
            patch.object(TitleGeneratorNode, "_topic_model", new=fake),
            patch("ee.hogai.core.title_generator.nodes.get_stream_writer", return_value=mock_writer),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            node.run(
                AssistantState(messages=[HumanMessage(content="Show me my NPS")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
        self.assertEqual(len(written), 1)
        self.assertIsInstance(written[0], ConversationTitleAction)
        self.assertEqual(written[0].topic, "surveys")

    def test_falls_back_to_title_only_when_topic_generation_fails(self):
        with (
            patch("ee.hogai.core.title_generator.nodes.has_conversation_topic_feature_flag", return_value=True),
            patch.object(TitleGeneratorNode, "_topic_model", new=RunnableLambda(_raise)),
            patch.object(
                TitleGeneratorNode,
                "_model",
                new=RunnableLambda(lambda _: LangchainAIMessage(content="Fallback title")),
            ),
        ):
            node = TitleGeneratorNode(self.team, self.user)
            node.run(
                AssistantState(messages=[HumanMessage(content="How many people visited my site?")]),
                {"configurable": {"thread_id": self.conversation.id}},
            )
        self.conversation.refresh_from_db()
        self.assertEqual(self.conversation.title, "Fallback title")
        self.assertIsNone(self.conversation.topic)

    def test_handles_json_content_without_error(self):
        """Test that title generation works when user message contains JSON with curly braces."""
        json_content = """Hi Max,

The query below is currently set up as an SQL insight, but the visualization options for SQL insights are quite limited. Could you help convert this into a Trends Insight instead?

```sql
{
  "kind": "DataVisualizationNode",
  "source": {
    "kind": "HogQLQuery",
    "query": "WITH eligible_users AS (SELECT DISTINCT distinct_id FROM events WHERE event = 'CompleteRegistration' AND timestamp < now() - INTERVAL 7 DAY) SELECT e.event, count(e.uuid) AS event_count FROM events e CROSS JOIN eligible_users eu WHERE e.distinct_id = eu.distinct_id AND e.timestamp >= now() - INTERVAL 30 DAY AND e.timestamp < now() GROUP BY e.event ORDER BY event_count DESC"
  },
  "tableSettings": {
    "conditionalFormatting": []
  },
  "chartSettings": {}
}
```"""

        with patch(
            "ee.hogai.core.title_generator.nodes.TitleGeneratorNode._model",
            return_value=FakeChatOpenAI(responses=[LangchainAIMessage(content="Convert SQL to trends")]),
        ):
            node = TitleGeneratorNode(self.team, self.user)

            # This should not raise a KeyError about missing template variables
            new_state = node.run(
                AssistantState(messages=[HumanMessage(content=json_content)]),
                {"configurable": {"thread_id": self.conversation.id}},
            )

            self.assertIsNone(new_state)
            self.conversation.refresh_from_db()
            self.assertEqual(self.conversation.title, "Convert SQL to trends")


class TestStripForeignScriptSuffix(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "cyrillic_word",
                "Compare signups by month",
                "Comparing signup sources by month отчёт",
                "Comparing signup sources by month",
            ),
            (
                "chinese_phrase",
                "Which pages had the most views?",
                "Top pages by views 彩票开奖结果",
                "Top pages by views",
            ),
            ("arabic_word", "Show weekly retention", "Weekly retention overview تقرير", "Weekly retention overview"),
            ("keeps_digits_before_foreign_word", "Signups in 2025", "Signups in 2025 отчёт", "Signups in 2025"),
            ("keeps_closing_bracket", "Run a SQL query on signups", "Signups (SQL) отчёт", "Signups (SQL)"),
            ("drops_opening_bracket", "Top pages", "Top pages（彩票）", "Top pages"),
            (
                "keeps_script_the_user_wrote",
                "Сравни регистрации по месяцам",
                "Сравнение регистраций по месяцам",
                "Сравнение регистраций по месяцам",
            ),
            ("keeps_latin_acronym_in_non_latin_title", "Покажи регистрации", "Регистрации в SQL", "Регистрации в SQL"),
            ("keeps_title_with_no_allowed_letters", "Top pages", "热门页面", "热门页面"),
        ]
    )
    def test_strip_foreign_script_suffix(self, _name, user_input, title, expected):
        self.assertEqual(strip_foreign_script_suffix(title, user_input), expected)
