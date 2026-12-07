import uuid
import threading
import dataclasses
from collections.abc import Callable, Sequence
from typing import ClassVar, cast

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, call, patch

from django.test import SimpleTestCase

from parameterized import parameterized
from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.temporal.common.posthog_client import is_expected_activity_failure

from products.error_tracking.backend.logic import team_flags
from products.error_tracking.backend.logic.issue_tags import registry, runner
from products.error_tracking.backend.logic.issue_tags.flag import ISSUE_TAGS_FLAG, JEV_ISSUE_TAGS_FLAG
from products.error_tracking.backend.logic.issue_tags.registry import (
    JEV_STATE_PROPERTIES,
    IssueTagDefinition,
    JevTaggerConfig,
)
from products.error_tracking.backend.logic.issue_tags.runner import IssueTaggingSkipReason, TaggerRun, run_issue_taggers
from products.error_tracking.backend.logic.issue_tags.taggers import jev
from products.error_tracking.backend.logic.issue_tags.taggers.base import TagAnswer, TagContext
from products.error_tracking.backend.logic.issue_tags.taggers.jev import JevTagger
from products.error_tracking.backend.logic.severity_inference import SEVERITY_INFERENCE_MODEL
from products.error_tracking.backend.models import ErrorTrackingIssue, ErrorTrackingIssueTag
from products.error_tracking.backend.temporal.lifecycle.event_properties import IssueCreatedEventNotFoundError
from products.error_tracking.backend.temporal.lifecycle.issue_created.activities import (
    tag_issue_created_activity,
    tag_issue_created_merge_target_activity,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.types import (
    ISSUE_TAGS_UNAVAILABLE_ERROR_TYPE,
    IssueCreatedSnapshot,
    IssueCreatedWorkflowInputs,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.workflow import ISSUE_TAGS_START_TO_CLOSE_TIMEOUT
from products.ml_inference.backend.facade.contracts import (
    DecisionGatewayError,
    DecisionGatewayUnreachableError,
    DecisionQuestion,
    DecisionResult,
    DecisionsDisabledError,
    NoulAnswer,
)
from products.ml_inference.backend.facade.enums import DecisionQuestionType

Source = ErrorTrackingIssueTag.Source

DECIDE = "products.error_tracking.backend.logic.issue_tags.taggers.jev.ml_inference.decide_when_available"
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
            "TypeError: cart is undefined\nsubmitOrder in src/checkout/cart.ts line 42\nLevel: error",
            True,
            SEVERITY_INFERENCE_MODEL,
            "error_tracking_issue_tags",
        )
        assert decide.call_args.kwargs["timeout_seconds"] <= ISSUE_TAGS_START_TO_CLOSE_TIMEOUT.total_seconds() / 2
        assert list(answers) == ["blocks_checkout"]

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
        assert decide.call_args.args[0].state == (
            "TypeError: cart is undefined\nsubmitOrder in src/checkout/cart.ts line 42\nLevel: error"
        )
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

        def merge_then_answer(*args: object, **kwargs: object) -> DecisionResult:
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
        jev_slots = threading.BoundedSemaphore(1)

        with (
            patch(f"{ACTIVITIES}.ISSUE_TAG_WORKER_SLOTS", slots),
            patch(f"{ACTIVITIES}.JEV_CALL_WORKER_SLOTS", jev_slots),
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
        assert jev_slots.acquire(blocking=False)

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
        return IssueCreatedWorkflowInputs(
            notification_id=str(uuid.uuid4()),
            team_id=self.team.id,
            issue_id=str(issue.id),
            issue=IssueCreatedSnapshot(
                name="TypeError", description=None, status="active", created_at="2026-07-21T12:00:00Z"
            ),
            fingerprint="fingerprint",
            event_uuid=str(uuid.uuid4()),
            event_timestamp="2026-07-21T12:00:00Z",
        )
