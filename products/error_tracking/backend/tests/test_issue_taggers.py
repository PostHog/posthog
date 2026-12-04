import uuid
import threading
import dataclasses
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import ClassVar, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, call, patch

from django.db import connection
from django.db.utils import OperationalError
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from parameterized import parameterized
from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.temporal.common.posthog_client import is_expected_activity_failure

from products.error_tracking.backend.logic import team_flags
from products.error_tracking.backend.logic.issue_tags import enabled, registry, runner
from products.error_tracking.backend.logic.issue_tags.flag import ISSUE_TAGS_FLAG, JEV_ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import (
    JEV_STATE_PROPERTIES,
    IssueTagDefinition,
    JevTaggerConfig,
)
from products.error_tracking.backend.logic.issue_tags.runner import IssueTaggingSkipReason, TaggerRun, run_issue_taggers
from products.error_tracking.backend.logic.issue_tags.taggers import jev
from products.error_tracking.backend.logic.issue_tags.taggers.base import (
    JevTagAnswer,
    JevTagAnswers,
    TagAnswer,
    TagContext,
)
from products.error_tracking.backend.logic.issue_tags.taggers.jev import JevTagger
from products.error_tracking.backend.logic.severity_inference import SEVERITY_INFERENCE_FLAG, SEVERITY_INFERENCE_MODEL
from products.error_tracking.backend.models import ErrorTrackingIssue, ErrorTrackingIssueTag, ErrorTrackingIssueTagRule
from products.error_tracking.backend.temporal.lifecycle.event_properties import IssueCreatedEventNotFoundError
from products.error_tracking.backend.temporal.lifecycle.issue_created.activities import (
    infer_issue_created_severity_activity,
    tag_issue_created_activity,
    tag_issue_created_merge_target_activity,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.types import (
    ISSUE_TAGS_UNAVAILABLE_ERROR_TYPE,
    SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE,
    IssueCreatedSnapshot,
    IssueCreatedWorkflowInputs,
    IssueSeverityInferenceResult,
    SeverityInferenceSkipReason,
    SeveritySource,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.workflow import (
    SEVERITY_INFERENCE_START_TO_CLOSE_TIMEOUT,
)
from products.ml_inference.backend.facade.contracts import (
    ChoiceAnswer,
    DecisionGatewayError,
    DecisionGatewayUnreachableError,
    DecisionQuestion,
    DecisionRequest,
    DecisionResult,
    DecisionsDisabledError,
    NoulAnswer,
)
from products.ml_inference.backend.facade.enums import DecisionQuestionType

Source = ErrorTrackingIssueTag.Source

DECIDE = "products.error_tracking.backend.logic.issue_tags.taggers.jev.ml_inference.decide_when_available"
SEVERITY_DECIDE = "products.error_tracking.backend.logic.severity_inference.ml_inference.decide_when_available"
ACTIVITIES = "products.error_tracking.backend.temporal.lifecycle.issue_created.activities"

EVENT_PROPERTIES: dict[str, object] = {
    "$exception_list": [
        {
            "type": "TypeError",
            "value": "cart is undefined",
            "stacktrace": {
                "type": "resolved",
                "frames": [{"resolved_name": "submitOrder", "source": "src/checkout/cart.ts", "line": 42}],
            },
        }
    ],
    "$exception_level": "error",
}

BLOCKS_CHECKOUT = IssueTagDefinition(
    key="blocks_checkout",
    label="Blocks checkout",
    description="The error stops a user from paying.",
    question_version=2,
    enabled_flag=ISSUE_TAGS_FLAG,
    taggers=(JevTaggerConfig(instructions="Does this error stop a user from paying?", yes_at=0.8, no_at=0.2),),
)
RETRIES_ITSELF = IssueTagDefinition(
    key="retries_itself",
    label="Retries itself",
    description="The application retries the failed call by itself.",
    question_version=1,
    enabled_flag=ISSUE_TAGS_FLAG,
    taggers=(
        JevTaggerConfig(instructions="Does the application retry the failed call by itself?", yes_at=0.6, no_at=0.4),
    ),
)

NEW_TAGGER = cast(ErrorTrackingIssueTag.Source, "new_tagger")


@frozen
class _NewTaggerConfig:
    source: ClassVar[ErrorTrackingIssueTag.Source] = NEW_TAGGER


class _FailingTagger:
    source = NEW_TAGGER

    def __init__(self, error: Exception) -> None:
        self.error = error

    def applies(self, team_id: int) -> bool:
        return True

    def answer(self, context: TagContext, definitions: Sequence[IssueTagDefinition]) -> dict[str, TagAnswer]:
        raise self.error


def _decision(answers: dict[str, NoulAnswer]) -> DecisionResult:
    return DecisionResult(model="jev-model", answers=dict(answers), input_tokens=10)


def _flags_on(*flags: str) -> Callable[..., bool]:
    return lambda flag, *args, **kwargs: flag in flags


STATE = "TypeError: cart is undefined\nsubmitOrder in src/checkout/cart.ts line 42\nLevel: error"
CARD_DECLINED = "Did the payment provider decline the card?"
TIMED_OUT = "Did a network request time out?"


def _severity_answer(severity: str) -> ChoiceAnswer:
    return ChoiceAnswer(choice=severity, confidence=0.9, probabilities={severity: 0.9})


def _answer_every_question(severity: str) -> Callable[..., DecisionResult]:
    def decide(request: DecisionRequest, *, timeout_seconds: float | None = None) -> DecisionResult:
        return DecisionResult(
            model="jev-model",
            answers={
                key: _severity_answer(severity)
                if question.type == DecisionQuestionType.CHOICE
                else NoulAnswer(probability=0.9 if question.instructions == CARD_DECLINED else 0.1)
                for key, question in request.questions.items()
            },
            input_tokens=10,
        )

    return decide


def _issue_created_inputs(team_id: int, issue: ErrorTrackingIssue) -> IssueCreatedWorkflowInputs:
    return IssueCreatedWorkflowInputs(
        notification_id=str(uuid.uuid4()),
        team_id=team_id,
        issue_id=str(issue.id),
        issue=IssueCreatedSnapshot(
            name="TypeError", description=None, status="active", created_at="2026-07-21T12:00:00Z"
        ),
        fingerprint="fingerprint",
        event_uuid=str(uuid.uuid4()),
        event_timestamp="2026-07-21T12:00:00Z",
    )


# The severity activity reads the whole event, so its reads are recorded here. A Mapping and not a dict subclass,
# because dict's own `in`, `items` and `copy` read keys without a call to `__getitem__`.
class _RecordingProperties(Mapping[str, object]):
    def __init__(self, properties: dict[str, object]) -> None:
        self._properties = properties
        self.read: set[str] = set()

    def __getitem__(self, key: str) -> object:
        self.read.add(key)
        return self._properties[key]

    def __iter__(self) -> Iterator[str]:
        self.read.update(self._properties)
        return iter(self._properties)

    def __len__(self) -> int:
        return len(self._properties)


class TestJevTagger(SimpleTestCase):
    @parameterized.expand(
        [
            ("at_yes_threshold", 0.8, True),
            ("just_below_yes_threshold", 0.79, False),
            ("at_no_threshold", 0.2, False),
        ]
    )
    def test_applies_the_label_at_or_above_the_yes_threshold_and_logs_only_the_number_below_it(
        self, _name: str, probability: float, applied: bool
    ) -> None:
        context = self._context()

        with (
            patch(DECIDE, return_value=_decision({"blocks_checkout": NoulAnswer(probability=probability)})),
            patch.object(jev, "logger") as logger,
        ):
            answers = JevTagger().answer(context, [BLOCKS_CHECKOUT])

        label = TagAnswer(value=True, probability=probability, model="jev-model", question_version=2, set_by=None)
        assert answers == ({"blocks_checkout": label} if applied else {})
        below_threshold = call(
            "error_tracking_jev_tagger_below_threshold",
            team_id=1,
            issue_id=str(context.issue.id),
            key="blocks_checkout",
            probability=probability,
            write_only=True,
        )
        assert logger.info.call_args_list == ([] if applied else [below_threshold])

    def test_asks_only_the_first_tags_up_to_the_rule_limit(self) -> None:
        context = self._context()

        with (
            patch.object(jev, "MAX_JEV_RULES_PER_TEAM", 1),
            patch(DECIDE, return_value=_decision({"blocks_checkout": NoulAnswer(probability=0.9)})) as decide,
            patch.object(jev, "logger") as logger,
        ):
            answers = JevTagger().answer(context, [BLOCKS_CHECKOUT, RETRIES_ITSELF])

        assert (list(decide.call_args.args[0].questions), list(answers)) == (["blocks_checkout"], ["blocks_checkout"])
        logger.warning.assert_called_once_with(
            "error_tracking_jev_tagger_tags_left_out",
            team_id=1,
            issue_id=str(context.issue.id),
            left_out=["retries_itself"],
        )

    def test_builds_the_request_only_from_the_properties_that_hide_a_jev_tag(self) -> None:
        properties = {
            **EVENT_PROPERTIES,
            "$current_url": "https://shop.example.com/pay",
            "$lib": "web",
            "plan": "scale",
        }
        context = TagContext(issue=ErrorTrackingIssue(team_id=1), event_properties=properties)

        with (
            patch(DECIDE, return_value=_decision({})),
            patch.object(jev, "render_stacktrace", wraps=jev.render_stacktrace) as render,
            patch.object(jev, "build_exception_state", wraps=jev.build_exception_state) as build,
        ):
            JevTagger().answer(context, [BLOCKS_CHECKOUT])

        assert set(render.call_args.args[0]) == set(build.call_args.args[1]) == JEV_STATE_PROPERTIES

    def test_asks_every_tag_in_one_private_request_and_leaves_out_an_unanswered_tag(self) -> None:
        with patch(DECIDE, return_value=_decision({"blocks_checkout": NoulAnswer(probability=0.9)})) as decide:
            answers = JevTagger().answer(self._context(), [BLOCKS_CHECKOUT, RETRIES_ITSELF])

        request = decide.call_args.args[0]
        assert request.questions == {
            "blocks_checkout": DecisionQuestion(
                type=DecisionQuestionType.NOUL, instructions="Does this error stop a user from paying?"
            ),
            "retries_itself": DecisionQuestion(
                type=DecisionQuestionType.NOUL, instructions="Does the application retry the failed call by itself?"
            ),
        }
        assert (request.state, request.privacy_mode, request.model, request.ai_product) == (
            STATE,
            True,
            SEVERITY_INFERENCE_MODEL,
            "error_tracking_issue_tags",
        )
        assert list(answers) == ["blocks_checkout"]

    @parameterized.expand(
        [
            ("at_the_yes_threshold", "blocks_checkout", 2, 0.8, True, False),
            ("below_the_yes_threshold", "blocks_checkout", 2, 0.79, False, True),
            ("to_an_older_version", "blocks_checkout", 1, 0.9, False, False),
            ("to_another_tag_only", "retries_itself", 1, 0.9, False, False),
        ]
    )
    def test_applies_the_answers_on_the_context_without_a_model_call(
        self, _name: str, key: str, question_version: int, probability: float, applied: bool, logged: bool
    ) -> None:
        answer = JevTagAnswer(key=key, question_version=question_version, probability=probability)
        context = TagContext(
            issue=ErrorTrackingIssue(team_id=1),
            event_properties=EVENT_PROPERTIES,
            jev_tag_answers=JevTagAnswers(model="severity-model", answers=(answer,)),
        )

        with patch(DECIDE) as decide, patch.object(jev, "logger") as logger:
            answers = JevTagger().answer(context, [BLOCKS_CHECKOUT])

        label = TagAnswer(value=True, probability=probability, model="severity-model", question_version=2, set_by=None)
        assert answers == ({"blocks_checkout": label} if applied else {})
        below_threshold = call(
            "error_tracking_jev_tagger_below_threshold",
            team_id=1,
            issue_id=str(context.issue.id),
            key="blocks_checkout",
            probability=probability,
            write_only=True,
        )
        assert logger.info.call_args_list == ([below_threshold] if logged else [])
        decide.assert_not_called()

    def test_a_probability_outside_0_to_1_does_not_stop_the_other_tags(self) -> None:
        decision = _decision(
            {"blocks_checkout": NoulAnswer(probability=1.01), "retries_itself": NoulAnswer(probability=0.9)}
        )

        with patch(DECIDE, return_value=decision):
            answers = JevTagger().answer(self._context(), [BLOCKS_CHECKOUT, RETRIES_ITSELF])

        assert answers == {
            "retries_itself": TagAnswer(value=True, probability=0.9, model="jev-model", question_version=1, set_by=None)
        }

    def test_does_not_apply_and_reads_no_database_with_the_jev_flag_off(self) -> None:
        with patch.object(team_flags, "feature_enabled_or_false", new=_flags_on(ISSUE_TAGS_FLAG)):
            assert not JevTagger().applies(team_id=1)

    def _context(self) -> TagContext:
        return TagContext(issue=ErrorTrackingIssue(team_id=1), event_properties=EVENT_PROPERTIES)


@patch.object(registry, "ISSUE_TAG_DEFINITIONS", (BLOCKS_CHECKOUT,))
@patch.object(team_flags, "feature_enabled_or_false", new=_flags_on(ISSUE_TAGS_FLAG, JEV_ISSUE_TAGS_FLAG))
class TestRunIssueTaggers(BaseTest):
    def test_stores_the_jev_answer_to_a_tag(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        with patch(DECIDE, return_value=_decision({"blocks_checkout": NoulAnswer(probability=0.9)})) as decide:
            result = run_issue_taggers(self.team.id, issue.id, lambda team: EVENT_PROPERTIES)

        assert result == (TaggerRun(source=Source.JEV),)
        assert decide.call_args.args[0].state == STATE
        tag = ErrorTrackingIssueTag.objects.for_team(self.team.id).get(issue=issue)
        assert (tag.key, tag.value, tag.probability, tag.source, tag.model) == (
            "blocks_checkout",
            True,
            0.9,
            Source.JEV,
            "jev-model",
        )

    @parameterized.expand(
        [
            ("issue_tags_off", set(), True, IssueTaggingSkipReason.DISABLED),
            ("jev_tags_off", {ISSUE_TAGS_FLAG}, True, IssueTaggingSkipReason.NO_TAGGER),
            (
                "ai_data_processing_not_approved",
                {ISSUE_TAGS_FLAG, JEV_ISSUE_TAGS_FLAG},
                False,
                IssueTaggingSkipReason.NO_TAGGER,
            ),
        ]
    )
    def test_reads_no_event_and_asks_no_model_when_no_tagger_applies(
        self, _name: str, flags_on: set[str], ai_approved: bool, expected: IssueTaggingSkipReason
    ) -> None:
        self.organization.is_ai_data_processing_approved = ai_approved
        self.organization.save()
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        load_event_properties = MagicMock(return_value=EVENT_PROPERTIES)

        with (
            patch.object(team_flags, "feature_enabled_or_false", new=_flags_on(*flags_on)),
            patch(DECIDE) as decide,
        ):
            result = run_issue_taggers(self.team.id, issue.id, load_event_properties)

        assert result == expected
        load_event_properties.assert_not_called()
        decide.assert_not_called()

    def test_a_failing_tagger_does_not_stop_the_next_one(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        error = RuntimeError("tagger bug")
        definition = dataclasses.replace(BLOCKS_CHECKOUT, taggers=(_NewTaggerConfig(), *BLOCKS_CHECKOUT.taggers))

        with (
            patch.object(registry, "ISSUE_TAG_DEFINITIONS", (definition,)),
            patch.object(runner, "TAGGERS", (_FailingTagger(error), JevTagger())),
            patch(DECIDE, return_value=_decision({"blocks_checkout": NoulAnswer(probability=0.9)})),
        ):
            result = run_issue_taggers(self.team.id, issue.id, lambda team: EVENT_PROPERTIES)

        assert result == (
            TaggerRun(source=NEW_TAGGER, error=error),
            TaggerRun(source=Source.JEV),
        )
        assert ErrorTrackingIssueTag.objects.for_team(self.team.id).get(issue=issue).value is True

    def test_returns_cleanly_when_a_merge_removes_the_issue_while_jev_answers(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        def merge_then_answer(_: object) -> DecisionResult:
            ErrorTrackingIssue.objects.filter(id=issue.id).delete()
            return _decision({"blocks_checkout": NoulAnswer(probability=0.9)})

        with patch(DECIDE, side_effect=merge_then_answer):
            result = run_issue_taggers(self.team.id, issue.id, lambda team: EVENT_PROPERTIES)

        assert result == IssueTaggingSkipReason.ISSUE_MISSING


@patch.object(registry, "ISSUE_TAG_DEFINITIONS", (BLOCKS_CHECKOUT,))
@patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
class TestTagIssueCreatedActivity(BaseTest):
    @parameterized.expand(
        [
            ("rate_limited", DecisionGatewayError(429, "rate limited"), ApplicationError, "unavailable"),
            ("gateway_down", DecisionGatewayError(503, "unavailable"), ApplicationError, "unavailable"),
            ("unreachable", DecisionGatewayUnreachableError("timeout"), ApplicationError, "unavailable"),
            ("tagger_bug", ValueError("malformed answer"), ValueError, "failed"),
            ("rejected", DecisionGatewayError(422, "bad request"), None, "gateway_rejected"),
            ("decisions_off", DecisionsDisabledError(1), None, "decisions_unavailable"),
        ]
    )
    def test_retries_a_transient_failure_or_a_bug_and_skips_the_rest(
        self, _name: str, decide_error: Exception, raises: type[Exception] | None, outcome: str
    ) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        slots = threading.BoundedSemaphore(1)

        with (
            patch(f"{ACTIVITIES}.ISSUE_TAG_WORKER_SLOTS", slots),
            patch(f"{ACTIVITIES}.fetch_event_properties", return_value=EVENT_PROPERTIES),
            patch(DECIDE, side_effect=decide_error),
            patch(f"{ACTIVITIES}.ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES") as outcomes,
        ):
            if raises is None:
                tag_issue_created_activity(self._inputs(issue))
            else:
                with self.assertRaises(raises) as raised:
                    tag_issue_created_activity(self._inputs(issue))
                if isinstance(raised.exception, ApplicationError):
                    assert raised.exception.type == ISSUE_TAGS_UNAVAILABLE_ERROR_TYPE
                    assert not raised.exception.non_retryable
                    assert is_expected_activity_failure(raised.exception)

        outcomes.labels.assert_called_once_with(tagger="jev", outcome=outcome)
        outcomes.labels.return_value.inc.assert_called_once_with()
        assert not ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=issue).exists()
        assert slots.acquire(blocking=False)

    @parameterized.expand(
        [
            ("new_issue", tag_issue_created_activity, "ISSUE_TAG_WORKER_SLOTS", "ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES"),
            (
                "merge_target",
                tag_issue_created_merge_target_activity,
                "MERGE_TARGET_TAG_WORKER_SLOTS",
                "ERROR_TRACKING_MERGE_TARGET_TAGGER_OUTCOMES",
            ),
        ]
    )
    def test_skips_without_reading_the_event_when_every_tag_slot_is_in_use(
        self,
        _name: str,
        tag_activity: Callable[[IssueCreatedWorkflowInputs], None],
        slots_name: str,
        outcomes_name: str,
    ) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)
        slots = threading.BoundedSemaphore(1)
        slots.acquire()

        with (
            patch(f"{ACTIVITIES}.{slots_name}", slots),
            patch(f"{ACTIVITIES}.fetch_event_properties") as fetch_event_properties,
            patch(DECIDE) as decide,
            patch(f"{ACTIVITIES}.{outcomes_name}") as outcomes,
        ):
            tag_activity(self._inputs(issue))

        outcomes.labels.assert_called_once_with(tagger="none", outcome="worker_busy")
        fetch_event_properties.assert_not_called()
        decide.assert_not_called()

    def test_skips_without_a_retry_when_the_exception_event_is_missing(self) -> None:
        issue = ErrorTrackingIssue.objects.create(team=self.team)

        with (
            patch(f"{ACTIVITIES}.fetch_event_properties", side_effect=IssueCreatedEventNotFoundError("gone")),
            patch(DECIDE) as decide,
            patch(f"{ACTIVITIES}.ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES") as outcomes,
        ):
            tag_issue_created_activity(self._inputs(issue))

        outcomes.labels.assert_called_once_with(tagger="none", outcome="event_missing")
        decide.assert_not_called()

    def _inputs(self, issue: ErrorTrackingIssue) -> IssueCreatedWorkflowInputs:
        return _issue_created_inputs(self.team.id, issue)


@patch(f"{ACTIVITIES}.fetch_event_properties", new=lambda team, inputs: EVENT_PROPERTIES)
@patch.object(team_flags, "feature_enabled_or_false", new=lambda *args, **kwargs: True)
class TestSeverityActivityTagQuestions(BaseTest):
    issue: ErrorTrackingIssue
    card_declined: ErrorTrackingIssueTagRule
    timed_out: ErrorTrackingIssueTagRule

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.issue = ErrorTrackingIssue.objects.create(team=cls.team, severity="high")
        cls._rule("Checkout", order_key=0)
        cls.card_declined = cls._rule(
            "Card declined", order_key=1, kind=ErrorTrackingIssueTagRule.Kind.DECISION_MODEL, question=CARD_DECLINED
        )
        cls.timed_out = cls._rule(
            "Timed out", order_key=2, kind=ErrorTrackingIssueTagRule.Kind.DECISION_MODEL, question=TIMED_OUT, version=3
        )

    @parameterized.expand(
        [
            (
                "and_moves_the_severity",
                "critical",
                IssueSeverityInferenceResult(resolved=True, stored_severity="critical"),
            ),
            ("and_keeps_the_severity", "high", IssueSeverityInferenceResult(resolved=True, stored_severity="high")),
        ]
    )
    def test_asks_the_tag_questions_in_the_severity_request_and_returns_their_answers(
        self, _name: str, severity: str, severity_result: IssueSeverityInferenceResult
    ) -> None:
        with patch(SEVERITY_DECIDE, side_effect=_answer_every_question(severity)) as decide:
            result = infer_issue_created_severity_activity(self._inputs())

        (request,) = [request_call.args[0] for request_call in decide.call_args_list]
        assert list(request.questions) == ["severity", self.card_declined.key, self.timed_out.key]
        assert request.questions[self.timed_out.key] == DecisionQuestion(
            type=DecisionQuestionType.NOUL, instructions=TIMED_OUT
        )
        assert (request.state, request.privacy_mode, request.model, request.ai_product) == (
            STATE,
            True,
            SEVERITY_INFERENCE_MODEL,
            "ml_inference",
        )
        assert result == dataclasses.replace(
            severity_result,
            jev_tag_answers=JevTagAnswers(
                model="jev-model",
                answers=(
                    JevTagAnswer(key=self.card_declined.key, question_version=1, probability=0.9),
                    JevTagAnswer(key=self.timed_out.key, question_version=3, probability=0.1),
                ),
            ),
        )
        self.issue.refresh_from_db()
        assert self.issue.severity == severity_result.stored_severity
        assert not ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=self.issue).exists()

    @parameterized.expand(
        [
            ("and_gets_one", "critical", IssueSeverityInferenceResult(resolved=True, stored_severity="critical")),
            (
                "and_gets_none_again",
                "catastrophic",
                IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.UNEXPECTED_ANSWER),
            ),
        ]
    )
    def test_asks_for_the_severity_alone_when_the_shared_answer_names_no_severity(
        self, _name: str, severity_alone: str, severity_result: IssueSeverityInferenceResult
    ) -> None:
        def decide(request: DecisionRequest, *, timeout_seconds: float | None = None) -> DecisionResult:
            severity = "catastrophic" if len(request.questions) > 1 else severity_alone
            return _answer_every_question(severity)(request)

        with patch(SEVERITY_DECIDE, side_effect=decide) as decide_mock:
            result = infer_issue_created_severity_activity(self._inputs())

        assert [list(request_call.args[0].questions) for request_call in decide_mock.call_args_list] == [
            ["severity", self.card_declined.key, self.timed_out.key],
            ["severity"],
        ]
        assert [request_call.kwargs["timeout_seconds"] for request_call in decide_mock.call_args_list] == [10.0, 20.0]
        assert result == dataclasses.replace(
            severity_result,
            jev_tag_answers=JevTagAnswers(
                model="jev-model",
                answers=(
                    JevTagAnswer(key=self.card_declined.key, question_version=1, probability=0.9),
                    JevTagAnswer(key=self.timed_out.key, question_version=3, probability=0.1),
                ),
            ),
        )

    def test_the_tag_activity_stores_the_tags_of_the_severity_request_without_a_model_call(self) -> None:
        with patch(SEVERITY_DECIDE, side_effect=_answer_every_question("critical")):
            result = infer_issue_created_severity_activity(self._inputs())
        with patch(DECIDE) as decide:
            tag_issue_created_activity(dataclasses.replace(self._inputs(), jev_tag_answers=result.jev_tag_answers))

        tags = ErrorTrackingIssueTag.objects.for_team(self.team.id).filter(issue=self.issue)
        assert [(tag.key, tag.value, tag.probability, tag.source, tag.model, tag.question_version) for tag in tags] == [
            (self.card_declined.key, True, 0.9, Source.JEV, "jev-model", 1)
        ]
        decide.assert_not_called()

    def test_asks_only_the_first_tag_questions_up_to_the_rule_limit(self) -> None:
        with (
            patch.object(enabled, "MAX_JEV_RULES_PER_TEAM", 1),
            patch(SEVERITY_DECIDE, side_effect=_answer_every_question("critical")) as decide,
        ):
            result = infer_issue_created_severity_activity(self._inputs())

        assert list(decide.call_args.args[0].questions) == ["severity", self.card_declined.key]
        assert result.jev_tag_answers == JevTagAnswers(
            model="jev-model", answers=(JevTagAnswer(key=self.card_declined.key, question_version=1, probability=0.9),)
        )

    def test_builds_the_request_with_tag_questions_only_from_the_properties_that_hide_a_jev_tag(self) -> None:
        properties = _RecordingProperties(
            {**EVENT_PROPERTIES, "$current_url": "https://shop.example.com/pay", "$lib": "web", "plan": "scale"}
        )

        with (
            patch(f"{ACTIVITIES}.fetch_event_properties", return_value=properties),
            patch(SEVERITY_DECIDE, side_effect=_answer_every_question("critical")) as decide,
        ):
            infer_issue_created_severity_activity(self._inputs())

        assert list(decide.call_args.args[0].questions) == ["severity", self.card_declined.key, self.timed_out.key]
        assert properties.read <= JEV_STATE_PROPERTIES

    @parameterized.expand(
        [
            ("with_the_jev_flag_off", {SEVERITY_INFERENCE_FLAG, ISSUE_TAGS_FLAG}, 1),
            ("with_the_tags_flag_off", {SEVERITY_INFERENCE_FLAG, JEV_ISSUE_TAGS_FLAG}, 1),
            ("on_a_retry", {SEVERITY_INFERENCE_FLAG, ISSUE_TAGS_FLAG, JEV_ISSUE_TAGS_FLAG}, 2),
        ]
    )
    def test_asks_for_the_severity_alone_and_reads_no_rule(self, _name: str, flags_on: set[str], attempt: int) -> None:
        with (
            patch.object(team_flags, "feature_enabled_or_false", new=_flags_on(*flags_on)),
            patch(f"{ACTIVITIES}.current_activity_attempt", return_value=attempt),
            patch(SEVERITY_DECIDE, side_effect=_answer_every_question("critical")) as decide,
            patch(f"{ACTIVITIES}.logger") as logger,
            CaptureQueriesContext(connection) as queries,
        ):
            result = infer_issue_created_severity_activity(self._inputs())

        assert [list(request_call.args[0].questions) for request_call in decide.call_args_list] == [["severity"]]
        assert decide.call_args.kwargs == {"timeout_seconds": None}
        assert result == IssueSeverityInferenceResult(resolved=True, stored_severity="critical")
        assert not [query for query in queries.captured_queries if "errortrackingissuetagrule" in query["sql"]]
        logger.warning.assert_not_called()

    def test_asks_for_the_severity_alone_when_the_rules_read_fails(self) -> None:
        rules_read_error = OperationalError(f"connection lost while reading {CARD_DECLINED}")

        with (
            patch(f"{ACTIVITIES}.enabled_jev_tag_definitions", side_effect=rules_read_error),
            patch(SEVERITY_DECIDE, side_effect=_answer_every_question("critical")) as decide,
            patch(f"{ACTIVITIES}.logger") as logger,
        ):
            result = infer_issue_created_severity_activity(self._inputs())

        assert [list(request_call.args[0].questions) for request_call in decide.call_args_list] == [["severity"]]
        assert result == IssueSeverityInferenceResult(resolved=True, stored_severity="critical")
        logger.warning.assert_called_once_with(
            "error_tracking_severity_inference_tag_questions_unavailable",
            team_id=self.team.id,
            issue_id=str(self.issue.id),
            error_type="OperationalError",
        )

    @parameterized.expand(
        [
            ("with_a_client_error", DecisionGatewayError(422, f"cannot answer: {CARD_DECLINED}")),
            ("with_an_answer_it_cannot_read", DecisionGatewayError(200, "decision response has an unreadable answer")),
        ]
    )
    def test_asks_for_the_severity_alone_after_the_gateway_rejects_the_tag_questions(
        self, _name: str, rejection: DecisionGatewayError
    ) -> None:
        severity_alone = DecisionResult(
            model="jev-model", answers={"severity": _severity_answer("critical")}, input_tokens=10
        )

        with (
            patch(SEVERITY_DECIDE, side_effect=[rejection, severity_alone]) as decide,
            patch(f"{ACTIVITIES}.logger") as logger,
        ):
            result = infer_issue_created_severity_activity(self._inputs())

        assert [list(request_call.args[0].questions) for request_call in decide.call_args_list] == [
            ["severity", self.card_declined.key, self.timed_out.key],
            ["severity"],
        ]
        time_limits = [request_call.kwargs["timeout_seconds"] for request_call in decide.call_args_list]
        assert time_limits == [10.0, 20.0]
        assert sum(time_limits) < SEVERITY_INFERENCE_START_TO_CLOSE_TIMEOUT.total_seconds()
        assert result == IssueSeverityInferenceResult(resolved=True, stored_severity="critical")
        self.issue.refresh_from_db()
        assert self.issue.severity == "critical"
        logger.warning.assert_called_once_with(
            "error_tracking_severity_inference_tag_questions_rejected",
            team_id=self.team.id,
            issue_id=str(self.issue.id),
            status_code=rejection.status_code,
        )

    @parameterized.expand(
        [
            ("rate_limited", DecisionGatewayError(429, f"rate limited: {CARD_DECLINED}")),
            ("gateway_down", DecisionGatewayError(503, f"unavailable: {CARD_DECLINED}")),
            ("unreachable", DecisionGatewayUnreachableError("timeout")),
        ]
    )
    def test_leaves_a_transient_failure_of_the_request_with_tag_questions_to_the_activity_retry(
        self, _name: str, transient_error: Exception
    ) -> None:
        with patch(SEVERITY_DECIDE, side_effect=transient_error) as decide:
            with self.assertRaises(ApplicationError) as raised:
                infer_issue_created_severity_activity(self._inputs())

        assert raised.exception.type == SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE
        assert decide.call_count == 1
        # Error tracking gets the retry error with its causes, and a gateway response can quote a tag question.
        reported: list[BaseException] = []
        error: BaseException | None = raised.exception
        while error is not None:
            reported.append(error)
            error = error.__cause__ if error.__suppress_context__ else error.__context__
        assert not [error for error in reported if CARD_DECLINED in str(error)]

    @classmethod
    def _rule(cls, label: str, *, order_key: int, **fields: object) -> ErrorTrackingIssueTagRule:
        return ErrorTrackingIssueTagRule.objects.for_team(cls.team.id).create(
            team=cls.team,
            label=label,
            filters={"type": "AND", "values": []},
            bytecode=[],
            order_key=order_key,
            **fields,
        )

    def _inputs(self) -> IssueCreatedWorkflowInputs:
        inputs = _issue_created_inputs(self.team.id, self.issue)
        return dataclasses.replace(
            inputs,
            issue=dataclasses.replace(inputs.issue, severity=self.issue.severity),
            severity_source=SeveritySource.HEURISTIC,
        )
