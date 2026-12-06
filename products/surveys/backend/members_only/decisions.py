from enum import StrEnum
from typing import Any

from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum

MAX_OPEN_ANSWER_LENGTH = 4000
# Results of a survey that accepts anonymous answers stay hidden below this count,
# because a tally over one or two answers shows who gave them.
MIN_RESPONDENTS_FOR_RESULTS = 3
ANSWERABLE_QUESTION_TYPES = frozenset({"open", "rating", "single_choice", "multiple_choice"})


HOSTED_SURVEY_TYPE = "external_survey"


def members_only_problem(*, survey_type: str | None, questions: list[dict[str, Any]]) -> str | None:
    """Return why a survey cannot be limited to project members, or None when it can."""
    if survey_type != HOSTED_SURVEY_TYPE:
        return "Only a hosted survey can be limited to project members."
    unsupported = sorted({str(question.get("type")) for question in questions} - ANSWERABLE_QUESTION_TYPES)
    if unsupported:
        return f"A members-only survey cannot have questions of type: {', '.join(unsupported)}."
    return None


class Anonymity(LabeledStrEnum):
    NAMED = "named", "Named"
    ANONYMOUS = "anonymous", "Anonymous"
    RESPONDENT_CHOICE = "respondent_choice", "Respondent's choice"


class ResponseRefusal(StrEnum):
    NOT_RUNNING = "not_running"
    ALREADY_RESPONDED = "already_responded"
    ANONYMOUS_NOT_ALLOWED = "anonymous_not_allowed"
    NAMED_NOT_ALLOWED = "named_not_allowed"


class ResultsRefusal(LabeledStrEnum):
    RESPOND_FIRST = "respond_first", "Respond first"
    HIDDEN_BY_OWNER = "hidden_by_owner", "Hidden by owner"
    TOO_FEW_RESPONDENTS = "too_few_respondents", "Too few respondents"


@frozen
class ResponseDecision:
    anonymous: bool
    refusal: ResponseRefusal | None = None


@frozen
class InvalidAnswer:
    question_id: str
    reason: str


@frozen
class Answer:
    question_id: str
    value: str | None = None
    values: tuple[str, ...] | None = None


def decide_response(
    *,
    anonymity: Anonymity,
    allow_multiple_responses: bool,
    is_running: bool,
    has_responded: bool,
    anonymous_requested: bool | None,
) -> ResponseDecision:
    if anonymity == Anonymity.ANONYMOUS:
        anonymous = True
    elif anonymity == Anonymity.NAMED:
        anonymous = False
    else:
        # An omitted choice means anonymous, so that no client reveals an author by accident.
        anonymous = anonymous_requested is not False

    if not is_running:
        return ResponseDecision(anonymous=anonymous, refusal=ResponseRefusal.NOT_RUNNING)
    if anonymous_requested is False and anonymity == Anonymity.ANONYMOUS:
        return ResponseDecision(anonymous=anonymous, refusal=ResponseRefusal.NAMED_NOT_ALLOWED)
    if anonymous_requested is True and anonymity == Anonymity.NAMED:
        return ResponseDecision(anonymous=anonymous, refusal=ResponseRefusal.ANONYMOUS_NOT_ALLOWED)
    if has_responded and not allow_multiple_responses:
        return ResponseDecision(anonymous=anonymous, refusal=ResponseRefusal.ALREADY_RESPONDED)
    return ResponseDecision(anonymous=anonymous)


def decide_results_access(
    *,
    anonymity: Anonymity,
    show_results_to_respondents: bool,
    can_manage: bool,
    has_responded: bool,
    respondent_count: int,
) -> ResultsRefusal | None:
    # The count rule also applies to a manager, who could otherwise read a lone anonymous answer.
    if anonymity != Anonymity.NAMED and respondent_count < MIN_RESPONDENTS_FOR_RESULTS:
        return ResultsRefusal.TOO_FEW_RESPONDENTS
    if can_manage:
        return None
    if not show_results_to_respondents:
        return ResultsRefusal.HIDDEN_BY_OWNER
    if not has_responded:
        return ResultsRefusal.RESPOND_FIRST
    return None


@frozen
class _RatingBounds:
    low: int
    high: int


def _rating_bounds(question: dict[str, Any]) -> _RatingBounds:
    scale = int(question.get("scale") or 5)
    # A scale of 10 is the NPS scale, which starts at 0. Every other scale starts at 1.
    return _RatingBounds(low=0, high=10) if scale == 10 else _RatingBounds(low=1, high=scale)


def _check_answer(question: dict[str, Any], answer: Answer) -> tuple[str | list[str] | None, str | None]:
    question_type = question["type"]
    choices: list[str] = list(question.get("choices") or [])
    # With an open choice, the last configured choice is a label for free text.
    fixed_choices = choices[:-1] if question.get("hasOpenChoice") and choices else choices
    allows_free_text = bool(question.get("hasOpenChoice"))

    if question_type == "multiple_choice":
        selected = [value.strip() for value in (answer.values or ()) if value.strip()]
        if answer.value is not None:
            return None, "Send the selected choices in `values`."
        if len(set(selected)) != len(selected):
            return None, "A choice is selected more than once."
        free_text = [value for value in selected if value not in fixed_choices]
        if len(free_text) > (1 if allows_free_text else 0):
            return None, "A selected choice is not one of the question's choices."
        if any(len(value) > MAX_OPEN_ANSWER_LENGTH for value in free_text):
            return None, f"An answer can have at most {MAX_OPEN_ANSWER_LENGTH} characters."
        return (selected or None), None

    if answer.values is not None:
        return None, "Send the answer in `value`."
    text = (answer.value or "").strip()
    if not text:
        return None, None
    if question_type == "open":
        if len(text) > MAX_OPEN_ANSWER_LENGTH:
            return None, f"An answer can have at most {MAX_OPEN_ANSWER_LENGTH} characters."
        return text, None
    if question_type == "rating":
        bounds = _rating_bounds(question)
        if not text.isdigit() or not bounds.low <= int(text) <= bounds.high:
            return None, f"A rating must be a whole number from {bounds.low} to {bounds.high}."
        return text, None
    if text not in fixed_choices:
        if not allows_free_text:
            return None, "The answer is not one of the question's choices."
        if len(text) > MAX_OPEN_ANSWER_LENGTH:
            return None, f"An answer can have at most {MAX_OPEN_ANSWER_LENGTH} characters."
    return text, None


def check_answers(
    questions: list[dict[str, Any]], answers: list[Answer]
) -> tuple[dict[str, str | list[str]], list[InvalidAnswer]]:
    """Return the accepted answers by question id, and every problem found."""
    answerable = {str(q["id"]): q for q in questions if q.get("type") in ANSWERABLE_QUESTION_TYPES}
    accepted: dict[str, str | list[str]] = {}
    problems: list[InvalidAnswer] = []

    for answer in answers:
        question = answerable.get(answer.question_id)
        if question is None:
            problems.append(InvalidAnswer(question_id=answer.question_id, reason="This survey has no such question."))
            continue
        if answer.question_id in accepted:
            problems.append(InvalidAnswer(question_id=answer.question_id, reason="The question is answered twice."))
            continue
        value, problem = _check_answer(question, answer)
        if problem:
            problems.append(InvalidAnswer(question_id=answer.question_id, reason=problem))
        elif value is not None:
            accepted[answer.question_id] = value

    for question_id, question in answerable.items():
        answered_or_refused = question_id in accepted or any(p.question_id == question_id for p in problems)
        if not question.get("optional") and not answered_or_refused:
            problems.append(InvalidAnswer(question_id=question_id, reason="This question needs an answer."))

    return accepted, problems
