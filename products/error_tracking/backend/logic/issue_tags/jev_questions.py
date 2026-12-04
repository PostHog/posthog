from collections.abc import Sequence

import structlog

from products.error_tracking.backend.logic.issue_tags.registry import IssueTagDefinition, JevTaggerConfig
from products.error_tracking.backend.logic.issue_tags.taggers.base import JevTagAnswer, JevTagAnswers
from products.ml_inference.backend.facade.contracts import DecisionQuestion, DecisionResult, NoulAnswer
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)


def build_jev_questions(definitions: Sequence[IssueTagDefinition]) -> dict[str, DecisionQuestion]:
    return {
        definition.key: DecisionQuestion(
            type=DecisionQuestionType.NOUL, instructions=definition.tagger_config(JevTaggerConfig).instructions
        )
        for definition in definitions
    }


def read_jev_answers(team_id: int, definitions: Sequence[IssueTagDefinition], result: DecisionResult) -> JevTagAnswers:
    """The model's answers to the questions of `build_jev_questions`. A tag without a yes/no answer is left out."""
    answers = []
    for definition in definitions:
        answer = result.answers.get(definition.key)
        if not isinstance(answer, NoulAnswer):
            logger.warning(
                "error_tracking_jev_tagger_unexpected_answer", team_id=team_id, key=definition.key, answer=repr(answer)
            )
            continue
        answers.append(
            JevTagAnswer(
                key=definition.key, question_version=definition.question_version, probability=answer.probability
            )
        )
    return JevTagAnswers(model=result.model, answers=tuple(answers))
