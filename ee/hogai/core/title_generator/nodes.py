import logging
import unicodedata
from typing import cast

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer
from pydantic import BaseModel, Field

from posthog.schema import HumanMessage

from products.posthog_ai.backend.models.assistant import Conversation

from ee.hogai.core.node import AssistantNode
from ee.hogai.core.title_generator.prompts import TITLE_AND_TOPIC_GENERATION_PROMPT, TITLE_GENERATION_PROMPT
from ee.hogai.llm import MaxChatOpenAI
from ee.hogai.utils.feature_flags import has_conversation_topic_feature_flag
from ee.hogai.utils.helpers import find_last_message_of_type
from ee.hogai.utils.types import AssistantState, PartialAssistantState
from ee.hogai.utils.types.base import ConversationTitleAction

logger = logging.getLogger(__name__)

# Closing brackets and quotes end a phrase the title keeps, so the cleanup must not strip them.
_KEPT_TRAILING_PUNCTUATION_CATEGORIES = {"Pe", "Pf"}


def _letter_script(char: str) -> str | None:
    if not char.isalpha():
        return None
    # The first word of a Unicode character name is its script, for example "CYRILLIC" or "CJK".
    return unicodedata.name(char, "UNKNOWN").split(" ", 1)[0]


def strip_foreign_script_suffix(title: str, user_input: str) -> str:
    """Remove trailing words in a script that the user did not write.

    The title model sometimes appends a word in another script, such as a Cyrillic word or a Chinese
    phrase, to an English title. Chats cannot be renamed, so the title must not keep it. Latin is always
    allowed because titles use Latin acronyms such as SQL whatever the user's language is.
    """
    allowed_scripts = {script for char in user_input if (script := _letter_script(char))} | {"LATIN"}

    last_allowed_index = max(
        (index for index, char in enumerate(title) if _letter_script(char) in allowed_scripts), default=-1
    )
    # With no allowed letter left, stripping would leave no title at all, so keep the model's output.
    if last_allowed_index == -1:
        return title

    tail = title[last_allowed_index + 1 :]
    first_foreign_offset = next(
        (offset for offset, char in enumerate(tail) if _letter_script(char) not in (None, *allowed_scripts)), None
    )
    if first_foreign_offset is None:
        return title

    cleaned = title[: last_allowed_index + 1 + first_foreign_offset].rstrip()
    while (
        cleaned
        and unicodedata.category(cleaned[-1]).startswith("P")
        and unicodedata.category(cleaned[-1]) not in _KEPT_TRAILING_PUNCTUATION_CATEGORIES
    ):
        cleaned = cleaned[:-1].rstrip()
    return cleaned


class TitleAndTopic(BaseModel):
    title: str = Field(description="A crisp conversation title, ≤ 8 words, sentence case.")
    topic: Conversation.Topic = Field(description="The PostHog product domain the user's first question is about.")


class TitleGeneratorNode(AssistantNode):
    def run(self, state: AssistantState, config: RunnableConfig) -> PartialAssistantState | None:
        human_message = find_last_message_of_type(state.messages, HumanMessage)
        if not human_message:
            return None

        conversation = self._get_conversation(config["configurable"]["thread_id"])
        if not conversation or conversation.title:
            return None

        if has_conversation_topic_feature_flag(self._team, self._user):
            title, topic = self._generate_title_and_topic(human_message.content, config)
        else:
            title, topic = self._generate_title_only(human_message.content, config), None

        title = strip_foreign_script_suffix(title, human_message.content)
        conversation.title = title[: Conversation.TITLE_MAX_LENGTH].strip()
        if topic is not None:
            conversation.topic = topic
        conversation.save()

        # Emit the title and topic to the stream so the frontend updates immediately
        try:
            writer = get_stream_writer()
        except RuntimeError:
            pass  # Not in a streaming context (e.g. testing)
        else:
            writer(ConversationTitleAction(title=conversation.title, topic=conversation.topic))

        return None

    def _generate_title_only(self, user_input: str, config: RunnableConfig) -> str:
        runnable = (
            ChatPromptTemplate.from_messages([("system", TITLE_GENERATION_PROMPT), ("user", "{user_input}")])
            | self._model
            | StrOutputParser()
        )
        return runnable.invoke({"user_input": user_input}, config=config)

    def _generate_title_and_topic(self, user_input: str, config: RunnableConfig) -> tuple[str, str | None]:
        try:
            runnable = (
                ChatPromptTemplate.from_messages(
                    [("system", TITLE_AND_TOPIC_GENERATION_PROMPT), ("user", "{user_input}")]
                )
                | self._topic_model
            )
            result = cast(TitleAndTopic, runnable.invoke({"user_input": user_input}, config=config))
            return result.title, result.topic
        except Exception:
            # Never break title generation on a classification failure, fall back to title-only.
            logger.exception("title_topic_generation_failed, falling back to title-only")
            return self._generate_title_only(user_input, config), None

    def _build_model(self, *, max_completion_tokens: int, topic_classification: bool) -> MaxChatOpenAI:
        return MaxChatOpenAI(
            model="gpt-5.6-luna",
            reasoning_effort="low",
            # Reasoning tokens count against this cap, so it must leave room above the short title.
            max_completion_tokens=max_completion_tokens,
            user=self._user,
            team=self._team,
            streaming=False,
            stream_usage=False,
            disable_streaming=True,
            billable=True,
            posthog_properties={"topic_classification": topic_classification},
        )

    @property
    def _model(self):
        return self._build_model(max_completion_tokens=1024, topic_classification=False)

    @property
    def _topic_model(self):
        return self._build_model(max_completion_tokens=2048, topic_classification=True).with_structured_output(
            TitleAndTopic, method="json_schema", include_raw=False
        )
