from collections.abc import Sequence

import structlog

from products.error_tracking.backend.logic.issue_summaries import is_ai_data_processing_approved
from products.error_tracking.backend.logic.issue_tags.flag import JEV_ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import (
    JEV_STATE_PROPERTIES,
    MAX_JEV_RULES_PER_TEAM,
    IssueTagDefinition,
    JevTaggerConfig,
)
from products.error_tracking.backend.logic.issue_tags.taggers.base import ModelCallBusyError, TagAnswer, TagContext
from products.error_tracking.backend.logic.severity_inference import SEVERITY_INFERENCE_MODEL, build_exception_state
from products.error_tracking.backend.logic.team_flags import team_flag_enabled
from products.error_tracking.backend.models import ErrorTrackingIssueTag
from products.error_tracking.backend.temporal.lifecycle.rendering import render_stacktrace
from products.ml_inference.backend.facade import api as ml_inference
from products.ml_inference.backend.facade.contracts import DecisionQuestion, DecisionRequest, NoulAnswer
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)

TAG_STATE_MAX_TOKENS = 2000
ISSUE_TAGS_AI_PRODUCT = "error_tracking_issue_tags"
# Keep this well under ISSUE_TAGS_START_TO_CLOSE_TIMEOUT, because the same attempt also reads the issue and the event
# and writes the tags. A slow model then fails as an unreachable gateway, which the tag step retries, before Temporal
# times out the attempt.
JEV_CALL_TIMEOUT_SECONDS = 10.0


class JevTagger:
    source = ErrorTrackingIssueTag.Source.JEV

    def applies(self, team_id: int) -> bool:
        # The flag check comes first, so a team with the flag off reads no approval from Postgres.
        return team_flag_enabled(JEV_ISSUE_TAGS_FLAG, team_id) and is_ai_data_processing_approved(team_id)

    def answer(self, context: TagContext, definitions: Sequence[IssueTagDefinition]) -> dict[str, TagAnswer]:
        """Ask the tag questions in one decision request. Raises the ml_inference gateway errors unchanged.

        Answer nothing, and make no model call, for an event without a stack trace. Ask only the first
        MAX_JEV_RULES_PER_TEAM tags, in the order given, and answer nothing for the tags after them.
        Raise ModelCallBusyError, and make no model call, when the context's model call slot is not free.
        """
        properties = {name: value for name, value in context.event_properties.items() if name in JEV_STATE_PROPERTIES}
        stacktrace = render_stacktrace(properties, TAG_STATE_MAX_TOKENS)
        if not stacktrace:
            return {}
        asked, left_out = definitions[:MAX_JEV_RULES_PER_TEAM], definitions[MAX_JEV_RULES_PER_TEAM:]
        if left_out:
            logger.warning(
                "error_tracking_jev_tagger_tags_left_out",
                team_id=context.issue.team_id,
                issue_id=str(context.issue.id),
                left_out=[definition.key for definition in left_out],
            )
        configs = {definition.key: definition.tagger_config(JevTaggerConfig) for definition in asked}
        request = DecisionRequest(
            team_id=context.issue.team_id,
            state=build_exception_state(stacktrace, properties),
            questions={
                key: DecisionQuestion(type=DecisionQuestionType.NOUL, instructions=config.instructions)
                for key, config in configs.items()
            },
            model=SEVERITY_INFERENCE_MODEL,
            ai_product=ISSUE_TAGS_AI_PRODUCT,
            privacy_mode=True,
        )
        with context.model_call_slot() as call_may_start:
            if not call_may_start:
                raise ModelCallBusyError
            result = ml_inference.decide_when_available(request, timeout_seconds=JEV_CALL_TIMEOUT_SECONDS)
        answers: dict[str, TagAnswer] = {}
        for definition in asked:
            answer = result.answers.get(definition.key)
            if not isinstance(answer, NoulAnswer):
                logger.warning(
                    "error_tracking_jev_tagger_unexpected_answer",
                    team_id=context.issue.team_id,
                    key=definition.key,
                    answer=repr(answer),
                )
                continue
            if answer.probability < configs[definition.key].yes_at:
                # No row stores an answer below the threshold, so this log is the only record of how often the model
                # was unsure. The question and the request state stay out of it, because both hold customer text.
                # write_only keeps the line out of the project's own log entries, where it would tell a member the
                # answer of a tag that they may not see.
                logger.info(
                    "error_tracking_jev_tagger_below_threshold",
                    team_id=context.issue.team_id,
                    issue_id=str(context.issue.id),
                    key=definition.key,
                    probability=answer.probability,
                    write_only=True,
                )
                continue
            answers[definition.key] = TagAnswer(
                value=True,
                probability=answer.probability,
                model=result.model,
                question_version=definition.question_version,
                set_by=None,
            )
        return answers
