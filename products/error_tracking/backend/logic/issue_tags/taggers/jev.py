from collections.abc import Sequence

import structlog

from products.error_tracking.backend.logic.issue_summaries import is_ai_data_processing_approved
from products.error_tracking.backend.logic.issue_tags.flag import JEV_ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.jev_questions import build_jev_questions, read_jev_answers
from products.error_tracking.backend.logic.issue_tags.registry import (
    JEV_STATE_PROPERTIES,
    MAX_JEV_RULES_PER_TEAM,
    IssueTagDefinition,
    JevTaggerConfig,
)
from products.error_tracking.backend.logic.issue_tags.taggers.base import JevTagAnswers, TagAnswer, TagContext
from products.error_tracking.backend.logic.severity_inference import (
    SEVERITY_INFERENCE_MAX_TOKENS,
    SEVERITY_INFERENCE_MODEL,
    build_exception_state,
)
from products.error_tracking.backend.logic.team_flags import team_flag_enabled
from products.error_tracking.backend.models import ErrorTrackingIssueTag
from products.error_tracking.backend.temporal.lifecycle.rendering import render_stacktrace
from products.ml_inference.backend.facade import api as ml_inference
from products.ml_inference.backend.facade.contracts import DecisionRequest

logger = structlog.get_logger(__name__)

ISSUE_TAGS_AI_PRODUCT = "error_tracking_issue_tags"


class JevTagger:
    source = ErrorTrackingIssueTag.Source.JEV

    def applies(self, team_id: int) -> bool:
        # The flag check comes first, so a team with the flag off reads no approval from Postgres.
        return team_flag_enabled(JEV_ISSUE_TAGS_FLAG, team_id) and is_ai_data_processing_approved(team_id)

    def answer(self, context: TagContext, definitions: Sequence[IssueTagDefinition]) -> dict[str, TagAnswer]:
        """Return the tags that the decision model answers yes to. Raises the ml_inference gateway errors unchanged.

        With answers on the context, use them and make no model call. Without them, ask the tag questions in one
        decision request. Without them and without a stack trace on the event, answer nothing and make no model call.
        Only the first MAX_JEV_RULES_PER_TEAM tags count, in the order given. The tags after them get no answer.
        """
        asked, left_out = definitions[:MAX_JEV_RULES_PER_TEAM], definitions[MAX_JEV_RULES_PER_TEAM:]
        if left_out:
            logger.warning(
                "error_tracking_jev_tagger_tags_left_out",
                team_id=context.issue.team_id,
                issue_id=str(context.issue.id),
                left_out=[definition.key for definition in left_out],
            )
        answers = context.jev_tag_answers if context.jev_tag_answers is not None else self._ask(context, asked)
        if answers is None:
            return {}
        answers_by_key = {answer.key: answer for answer in answers.answers}
        labels: dict[str, TagAnswer] = {}
        for definition in asked:
            answer = answers_by_key.get(definition.key)
            # An edit to a rule's question gives the rule a new version. An answer to the old question says nothing
            # about the new one, so it applies no tag.
            if answer is None or answer.question_version != definition.question_version:
                continue
            if answer.probability < definition.tagger_config(JevTaggerConfig).yes_at:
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
            labels[definition.key] = TagAnswer(
                value=True,
                probability=answer.probability,
                model=answers.model,
                question_version=definition.question_version,
                set_by=None,
            )
        return labels

    def _ask(self, context: TagContext, definitions: Sequence[IssueTagDefinition]) -> JevTagAnswers | None:
        properties = {name: value for name, value in context.event_properties.items() if name in JEV_STATE_PROPERTIES}
        stacktrace = render_stacktrace(properties, SEVERITY_INFERENCE_MAX_TOKENS)
        if not stacktrace:
            return None
        result = ml_inference.decide_when_available(
            DecisionRequest(
                team_id=context.issue.team_id,
                state=build_exception_state(stacktrace, properties),
                questions=build_jev_questions(definitions),
                model=SEVERITY_INFERENCE_MODEL,
                ai_product=ISSUE_TAGS_AI_PRODUCT,
                privacy_mode=True,
            )
        )
        return read_jev_answers(context.issue.team_id, definitions, result)
