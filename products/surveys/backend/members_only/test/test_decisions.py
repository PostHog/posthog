from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.surveys.backend.members_only.decisions import (
    Anonymity,
    Answer,
    ResponseRefusal,
    ResultsRefusal,
    check_answers,
    decide_response,
    decide_results_access,
    members_only_problem,
)

QUESTIONS: list[dict[str, Any]] = [
    {"id": "day", "type": "single_choice", "question": "Which day?", "choices": ["Monday", "Friday"]},
    {"id": "score", "type": "rating", "question": "How was it?", "scale": 5, "optional": True},
    {"id": "nps", "type": "rating", "question": "Recommend?", "scale": 10, "optional": True},
    {
        "id": "topics",
        "type": "multiple_choice",
        "question": "Topics?",
        "choices": ["Pay", "Tools", "Other"],
        "hasOpenChoice": True,
        "optional": True,
    },
    {"id": "notes", "type": "open", "question": "Anything else?", "optional": True},
]


class TestMembersOnlyDecisions(SimpleTestCase):
    @parameterized.expand(
        [
            ("choice_omitted_is_anonymous", Anonymity.RESPONDENT_CHOICE, None, True, None),
            ("choice_named", Anonymity.RESPONDENT_CHOICE, False, False, None),
            ("choice_anonymous", Anonymity.RESPONDENT_CHOICE, True, True, None),
            ("anonymous_survey_ignores_omitted", Anonymity.ANONYMOUS, None, True, None),
            ("anonymous_survey_refuses_named", Anonymity.ANONYMOUS, False, True, ResponseRefusal.NAMED_NOT_ALLOWED),
            ("named_survey", Anonymity.NAMED, None, False, None),
            ("named_survey_refuses_anonymous", Anonymity.NAMED, True, False, ResponseRefusal.ANONYMOUS_NOT_ALLOWED),
        ]
    )
    def test_anonymity_of_a_response(
        self,
        _name: str,
        anonymity: Anonymity,
        requested: bool | None,
        expected_anonymous: bool,
        expected_refusal: ResponseRefusal | None,
    ) -> None:
        decision = decide_response(
            anonymity=anonymity,
            allow_multiple_responses=False,
            is_running=True,
            has_responded=False,
            anonymous_requested=requested,
        )
        assert (decision.anonymous, decision.refusal) == (expected_anonymous, expected_refusal)

    @parameterized.expand(
        [
            ("stopped", False, False, False, ResponseRefusal.NOT_RUNNING),
            ("second_response", True, True, False, ResponseRefusal.ALREADY_RESPONDED),
            ("second_response_allowed", True, True, True, None),
        ]
    )
    def test_when_a_response_is_refused(
        self,
        _name: str,
        is_running: bool,
        has_responded: bool,
        allow_multiple: bool,
        expected: ResponseRefusal | None,
    ) -> None:
        decision = decide_response(
            anonymity=Anonymity.RESPONDENT_CHOICE,
            allow_multiple_responses=allow_multiple,
            is_running=is_running,
            has_responded=has_responded,
            anonymous_requested=None,
        )
        assert decision.refusal == expected

    @parameterized.expand(
        [
            ("respondent_sees_results", Anonymity.ANONYMOUS, True, False, True, 3, None),
            (
                "manager_cannot_read_a_lone_anonymous_answer",
                Anonymity.ANONYMOUS,
                True,
                True,
                True,
                2,
                ResultsRefusal.TOO_FEW_RESPONDENTS,
            ),
            (
                "choice_survey_has_the_same_floor",
                Anonymity.RESPONDENT_CHOICE,
                True,
                True,
                True,
                2,
                ResultsRefusal.TOO_FEW_RESPONDENTS,
            ),
            ("named_survey_has_no_floor", Anonymity.NAMED, True, False, True, 1, None),
            ("must_respond_first", Anonymity.NAMED, True, False, False, 5, ResultsRefusal.RESPOND_FIRST),
            ("hidden_by_owner", Anonymity.NAMED, False, False, True, 5, ResultsRefusal.HIDDEN_BY_OWNER),
            ("manager_sees_hidden_results", Anonymity.NAMED, False, True, False, 5, None),
        ]
    )
    def test_who_sees_results(
        self,
        _name: str,
        anonymity: Anonymity,
        show_results: bool,
        can_manage: bool,
        has_responded: bool,
        respondent_count: int,
        expected: ResultsRefusal | None,
    ) -> None:
        refusal = decide_results_access(
            anonymity=anonymity,
            show_results_to_respondents=show_results,
            can_manage=can_manage,
            has_responded=has_responded,
            respondent_count=respondent_count,
        )
        assert refusal == expected

    @parameterized.expand(
        [
            ("configured_choice", [Answer(question_id="day", value="Friday")], {"day": "Friday"}, []),
            ("unknown_choice", [Answer(question_id="day", value="Sunday")], {}, ["day"]),
            ("required_question_missing", [Answer(question_id="notes", value="hi")], {"notes": "hi"}, ["day"]),
            ("blank_required_answer", [Answer(question_id="day", value="  ")], {}, ["day"]),
            (
                "unknown_question",
                [Answer(question_id="day", value="Monday"), Answer(question_id="x", value="1")],
                {"day": "Monday"},
                ["x"],
            ),
            (
                "rating_out_of_range",
                [Answer(question_id="day", value="Monday"), Answer(question_id="score", value="6")],
                {"day": "Monday"},
                ["score"],
            ),
            (
                "rating_not_a_number",
                [Answer(question_id="day", value="Monday"), Answer(question_id="score", value="high")],
                {"day": "Monday"},
                ["score"],
            ),
            (
                "nps_scale_starts_at_zero",
                [Answer(question_id="day", value="Monday"), Answer(question_id="nps", value="0")],
                {"day": "Monday", "nps": "0"},
                [],
            ),
            (
                "open_choice_takes_one_free_text",
                [Answer(question_id="day", value="Monday"), Answer(question_id="topics", values=("Pay", "Parking"))],
                {"day": "Monday", "topics": ["Pay", "Parking"]},
                [],
            ),
            (
                "open_choice_refuses_two_free_texts",
                [Answer(question_id="day", value="Monday"), Answer(question_id="topics", values=("Parking", "Lunch"))],
                {"day": "Monday"},
                ["topics"],
            ),
            (
                "same_question_twice",
                [Answer(question_id="day", value="Monday"), Answer(question_id="day", value="Friday")],
                {"day": "Monday"},
                ["day"],
            ),
        ]
    )
    def test_answer_checks(
        self,
        _name: str,
        answers: list[Answer],
        expected_accepted: dict[str, str | list[str]],
        expected_problem_ids: list[str],
    ) -> None:
        accepted, problems = check_answers(QUESTIONS, answers)
        assert accepted == expected_accepted
        assert [problem.question_id for problem in problems] == expected_problem_ids

    @parameterized.expand(
        [
            ("hosted_with_supported_questions", "external_survey", ["open", "rating"], False),
            ("popover", "popover", ["open"], True),
            ("api", "api", ["open"], True),
            ("hosted_with_a_link_question", "external_survey", ["open", "link"], True),
        ]
    )
    def test_which_surveys_can_be_members_only(
        self, _name: str, survey_type: str, question_types: list[str], refused: bool
    ) -> None:
        problem = members_only_problem(
            survey_type=survey_type, questions=[{"type": question_type} for question_type in question_types]
        )
        assert (problem is not None) == refused
