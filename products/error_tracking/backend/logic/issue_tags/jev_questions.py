from collections.abc import Sequence

import structlog

from products.error_tracking.backend.logic.issue_tags.enabled import jev_tag_definitions_for_enabled_team
from products.error_tracking.backend.logic.issue_tags.flag import JEV_ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.gate import issue_tags_enabled
from products.error_tracking.backend.logic.issue_tags.registry import (
    MAX_JEV_RULES_PER_TEAM,
    IssueTagDefinition,
    JevTaggerConfig,
)
from products.error_tracking.backend.logic.issue_tags.taggers.base import JevTagAnswer, JevTagAnswers
from products.error_tracking.backend.logic.team_flags import team_flag_enabled
from products.ml_inference.backend.facade.contracts import DecisionQuestion, DecisionResult, NoulAnswer
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)


def jev_definitions_for_severity_request(team_id: int) -> tuple[IssueTagDefinition, ...]:
    """The tags whose questions ride in the team's severity request. They are the tags that the Jev tagger asks about.

    Empty with ISSUE_TAGS_FLAG or JEV_ISSUE_TAGS_FLAG off. The flag checks come first, so such a team reads no rule.
    The caller checked AI data processing approval.
    """
    if not issue_tags_enabled(team_id) or not team_flag_enabled(JEV_ISSUE_TAGS_FLAG, team_id):
        return ()
    return jev_tag_definitions_for_enabled_team(team_id)[:MAX_JEV_RULES_PER_TEAM]


def jev_questions(definitions: Sequence[IssueTagDefinition]) -> dict[str, DecisionQuestion]:
    return {
        definition.key: DecisionQuestion(
            type=DecisionQuestionType.NOUL, instructions=definition.tagger_config(JevTaggerConfig).instructions
        )
        for definition in definitions
    }


def read_jev_answers(team_id: int, definitions: Sequence[IssueTagDefinition], result: DecisionResult) -> JevTagAnswers:
    """The model's answers to the questions that `jev_questions` built. A tag without a yes/no answer is left out."""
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
