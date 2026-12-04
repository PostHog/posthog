import json
import uuid
import asyncio
import dataclasses
from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import requests
from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from posthog.helpers.tiktoken_encoding import LLM_TOKEN_COUNT_PROXY_MODEL, get_tiktoken_encoding_for_model

from products.error_tracking.backend.logic.issue_tags.taggers.base import JevTagAnswer, JevTagAnswers
from products.error_tracking.backend.logic.severity_inference import SEVERITY_INFERENCE_MODEL, build_exception_state
from products.error_tracking.backend.temporal.fingerprint_embedding_result.types import (
    AutoMergeReopenedTarget,
    FingerprintEmbeddingMergeResult,
    FingerprintEmbeddingResultInputs,
)
from products.error_tracking.backend.temporal.lifecycle.change_log import CHANGE_LOG_PATCH, LifecycleChangeInputs
from products.error_tracking.backend.temporal.lifecycle.event_properties import (
    error_tracking_event_properties_key,
    fetch_event_properties,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created import workflow as issue_created_workflow
from products.error_tracking.backend.temporal.lifecycle.issue_created.activities import (
    generate_issue_created_embedding_activity,
    infer_issue_created_severity_activity,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.types import (
    EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE,
    SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE,
    GeneratedIssueEmbedding,
    IssueCreatedSnapshot,
    IssueCreatedWorkflowInputs,
    IssueCreatedWorkflowResult,
    IssueEmbeddingPreparationResult,
    IssueSeverityInferenceResult,
    SeverityInferenceSkipReason,
    SeveritySource,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.workflow import (
    ISSUE_TAGS_PATCH,
    MERGE_TARGET_TAGS_PATCH,
    SUMMARY_ON_WRITE_PATCH,
    ErrorTrackingIssueCreatedWorkflow,
)
from products.error_tracking.backend.temporal.lifecycle.issue_reopened.types import IssueReopenedWorkflowInputs
from products.error_tracking.backend.temporal.lifecycle.rendering import decode_token_prefix, render_stacktrace
from products.error_tracking.backend.temporal.lifecycle.types import LifecycleIssueSnapshot
from products.ml_inference.backend.facade.contracts import (
    ChoiceAnswer,
    DecisionGatewayError,
    DecisionGatewayUnreachableError,
    DecisionResult,
    DecisionsDisabledError,
)


def _inputs(fingerprint: str) -> IssueCreatedWorkflowInputs:
    event_uuid = str(uuid.uuid4())
    return IssueCreatedWorkflowInputs(
        notification_id=str(uuid.uuid4()),
        team_id=1,
        issue_id=str(uuid.uuid4()),
        issue=IssueCreatedSnapshot(
            name="TypeError",
            description="Something failed",
            status="active",
            created_at="2026-07-21T12:00:00Z",
            severity="high",
        ),
        fingerprint=fingerprint,
        event_uuid=event_uuid,
        event_timestamp="2026-07-21T12:00:00Z",
    )


def _embedding_preparation(inputs: IssueCreatedWorkflowInputs) -> IssueEmbeddingPreparationResult:
    return IssueEmbeddingPreparationResult(
        team_exists=True,
        embedding=GeneratedIssueEmbedding(
            merge_inputs=FingerprintEmbeddingResultInputs(
                team_id=inputs.team_id,
                fingerprint=inputs.fingerprint,
                rendering="type_message_and_stack",
                timestamp=inputs.issue.created_at,
                model_name="text-embedding-3-large-3072",
                embedding=[0.1, 0.2],
                source_issue_id=inputs.issue_id,
            ),
            content="TypeError: Something failed",
        ),
    )


@activity.defn(name="persist_issue_created_embedding_activity")
async def _persist_embedding(_: GeneratedIssueEmbedding) -> None:
    return None


TAG_ANSWERS = JevTagAnswers(
    model="jev-model", answers=(JevTagAnswer(key="rule_a", question_version=1, probability=0.9),)
)


def test_parse_inputs_accepts_cymbal_issue_created_notification() -> None:
    inputs = _inputs("fingerprint")
    payload = {
        **dataclasses.asdict(inputs),
        "type": "issue_created",
        "event_properties": {"$exception_list": [{"type": "TypeError", "value": "boom"}]},
    }

    assert ErrorTrackingIssueCreatedWorkflow.parse_inputs([json.dumps(payload)]) == inputs


def test_decode_token_prefix_does_not_emit_replacement_characters() -> None:
    encoding = get_tiktoken_encoding_for_model(LLM_TOKEN_COUNT_PROXY_MODEL)
    tokens = encoding.encode("hello 💥")

    assert encoding.decode(tokens[:2]) == "hello �"
    assert decode_token_prefix(encoding, tokens, max_tokens=2) == "hello"


@pytest.mark.parametrize(
    "properties,expected",
    [
        (
            {
                "$exception_list": [{"type": "TypeError", "mechanism": {"handled": False}}],
                "$exception_handled": True,
                "$exception_level": "error",
                "$current_url": "https://app.example.com/checkout/pay?token=secret#step-2",
                "$lib": "web",
            },
            "TypeError: boom\nHandled by the application: no\nLevel: error\nPage: app.example.com/checkout/pay\nSDK: web",
        ),
        (
            {"$exception_list": [{"type": "TypeError"}], "$exception_handled": False, "$current_url": "not a url"},
            "TypeError: boom",
        ),
        (
            {"$current_url": "https://user:password@app.example.com:8443/checkout?token=secret"},
            "TypeError: boom\nPage: app.example.com:8443/checkout",
        ),
        (
            {"$current_url": "https://[malformed.example.com/checkout"},
            "TypeError: boom",
        ),
    ],
)
def test_severity_state(properties: dict[str, object], expected: str) -> None:
    assert build_exception_state("TypeError: boom\n", properties) == expected


def test_stacktrace_rendering_matches_cymbal_embedding_content() -> None:
    event_properties: dict[str, object] = {
        "$exception_list": [
            {
                "type": "TypeError",
                "value": "failed",
                "stacktrace": {
                    "type": "resolved",
                    "frames": [
                        {
                            "mangled_name": "fallback",
                            "resolved_name": "",
                            "source": "",
                            "line": 0,
                            "column": 0,
                        },
                        {"mangled_name": "second", "source": "app.py", "line": 4},
                    ],
                },
            },
            {
                "type": "RawError",
                "value": "unresolved",
                "stacktrace": {
                    "type": "raw",
                    "frames": [{"function": "raw_function", "filename": "raw.py", "lineno": 5}],
                },
            },
        ]
    }

    assert render_stacktrace(event_properties, max_tokens=7000) == (
        "TypeError: failed\n in  line 0 column 0\nsecond in app.py line 4\nRawError: unresolved\n"
    )


@pytest.mark.parametrize(
    "side_effect,expected_type,expected_non_retryable,expect_captured",
    [
        # Transient outages (DNS/connection/timeout/5xx and malformed responses) are expected and
        # handled by the workflow's fail-open path, so they must not be captured to error tracking.
        (requests.Timeout("embedding timeout"), EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE, False, False),
        (requests.ConnectionError("Name or service not known"), EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE, False, False),
        (
            requests.HTTPError(response=MagicMock(status_code=500)),
            EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE,
            False,
            False,
        ),
        (KeyError("embedding"), EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE, False, False),
        # A genuine 4xx rejection is a real bug and stays captured.
        (requests.HTTPError(response=MagicMock(status_code=400)), "EmbeddingRequestRejected", True, True),
    ],
)
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.posthoganalytics.capture_exception")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.render_stacktrace")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.fetch_event_properties")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.Team.objects.get")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.generate_embedding")
def test_embedding_failure_classification_and_capture(
    generate_embedding: MagicMock,
    get_team: MagicMock,
    fetch_event_properties: MagicMock,
    render_stacktrace: MagicMock,
    capture_exception: MagicMock,
    side_effect: Exception,
    expected_type: str,
    expected_non_retryable: bool,
    expect_captured: bool,
) -> None:
    get_team.return_value.organization.is_ai_data_processing_approved = True
    fetch_event_properties.return_value = {"$exception_list": [{"type": "TypeError", "value": "boom"}]}
    render_stacktrace.return_value = "TypeError: boom"
    generate_embedding.side_effect = side_effect

    with pytest.raises(ApplicationError) as error:
        generate_issue_created_embedding_activity(_inputs("fingerprint"))

    assert error.value.type == expected_type
    assert error.value.non_retryable is expected_non_retryable
    assert capture_exception.called is expect_captured


@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.render_stacktrace")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.fetch_event_properties")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.Team.objects.get")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.generate_embedding")
def test_embedding_hands_elixir_issue_to_judge_before_clickhouse_has_it(
    generate_embedding: MagicMock,
    get_team: MagicMock,
    fetch_event_properties: MagicMock,
    render_stacktrace: MagicMock,
) -> None:
    get_team.return_value.organization.is_ai_data_processing_approved = True
    fetch_event_properties.return_value = {
        "$lib": "posthog-elixir",
        "$exception_list": [{"type": "TypeError", "value": "boom"}],
    }
    render_stacktrace.return_value = "TypeError: boom"
    generate_embedding.return_value = MagicMock(embedding=[0.1, 0.2])

    result = generate_issue_created_embedding_activity(_inputs("fingerprint"))

    assert result.embedding is not None
    assert result.embedding.merge_inputs.content == "TypeError: boom"


def _decision(choice: str) -> DecisionResult:
    return DecisionResult(
        model="severity-model",
        answers={"severity": ChoiceAnswer(choice=choice, confidence=0.9, probabilities={choice: 0.9})},
        input_tokens=10,
    )


@pytest.mark.parametrize(
    "enabled,ai_approved,decide_outcome,expected_result,expected_error_type",
    [
        (
            False,
            False,
            _decision("critical"),
            IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.DISABLED),
            None,
        ),
        (
            True,
            False,
            _decision("critical"),
            IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.AI_DATA_PROCESSING_NOT_APPROVED),
            None,
        ),
        (
            True,
            None,
            _decision("critical"),
            IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.AI_DATA_PROCESSING_NOT_APPROVED),
            None,
        ),
        (
            True,
            True,
            _decision("critical"),
            IssueSeverityInferenceResult(resolved=True, stored_severity="critical"),
            None,
        ),
        (
            True,
            True,
            _decision("catastrophic"),
            IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.UNEXPECTED_ANSWER),
            None,
        ),
        (
            True,
            True,
            DecisionsDisabledError(1),
            IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.DECISIONS_UNAVAILABLE),
            None,
        ),
        (
            True,
            True,
            DecisionGatewayError(422, "bad request"),
            IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.GATEWAY_REJECTED),
            None,
        ),
        (True, True, DecisionGatewayError(429, "rate limited"), None, SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE),
        (True, True, DecisionGatewayError(503, "unavailable"), None, SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE),
        (True, True, DecisionGatewayUnreachableError("timeout"), None, SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE),
    ],
)
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.posthoganalytics.capture_exception")
@patch(
    "products.error_tracking.backend.temporal.lifecycle.issue_created.activities.ERROR_TRACKING_SEVERITY_INFERENCE_OUTCOMES"
)
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.logger")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.apply_inferred_severity")
@patch("products.error_tracking.backend.logic.severity_inference.ml_inference.decide_when_available")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.fetch_event_properties")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.Team.objects.select_related")
@patch("products.error_tracking.backend.temporal.lifecycle.issue_created.activities.severity_inference_enabled")
def test_severity_inference_outcomes(
    severity_inference_enabled: MagicMock,
    select_related: MagicMock,
    fetch_event_properties: MagicMock,
    decide: MagicMock,
    apply_inferred_severity: MagicMock,
    logger: MagicMock,
    inference_outcomes: MagicMock,
    capture_exception: MagicMock,
    enabled: bool,
    ai_approved: bool | None,
    decide_outcome: DecisionResult | Exception,
    expected_result: IssueSeverityInferenceResult | None,
    expected_error_type: str | None,
) -> None:
    severity_inference_enabled.return_value = enabled
    select_related.return_value.get.return_value.organization.is_ai_data_processing_approved = ai_approved
    fetch_event_properties.return_value = {"$exception_list": [{"type": "TypeError", "value": "boom"}]}
    if isinstance(decide_outcome, Exception):
        decide.side_effect = decide_outcome
    else:
        decide.return_value = decide_outcome
    apply_inferred_severity.side_effect = lambda *args, inferred, **kwargs: SimpleNamespace(
        stored_severity=inferred, applied=True
    )
    inputs = dataclasses.replace(_inputs("fingerprint"), severity_source=SeveritySource.HEURISTIC)

    if expected_error_type is None:
        assert infer_issue_created_severity_activity(inputs) == expected_result
    else:
        with pytest.raises(ApplicationError) as error:
            infer_issue_created_severity_activity(inputs)
        assert error.value.type == expected_error_type
        assert not error.value.non_retryable
    if isinstance(decide_outcome, DecisionGatewayError) and decide_outcome.status_code == 422:
        warning = logger.warning.call_args
        assert warning.args[0] == "error_tracking_severity_inference_rejected"
        assert "detail" not in warning.kwargs
    if expected_result is None:
        expected_outcome = "unavailable"
        expected_severity = inputs.issue.severity or "none"
    else:
        expected_outcome = expected_result.skipped_reason or "inferred"
        expected_severity = expected_result.stored_severity or inputs.issue.severity or "none"
    inference_outcomes.labels.assert_called_once_with(outcome=expected_outcome, severity=expected_severity)
    inference_outcomes.labels.return_value.inc.assert_called_once_with()
    capture_exception.assert_not_called()
    if enabled and not ai_approved:
        fetch_event_properties.assert_not_called()
        decide.assert_not_called()
    elif enabled and isinstance(decide_outcome, DecisionResult):
        assert decide.call_args.args[0].model == SEVERITY_INFERENCE_MODEL
        assert decide.call_args.args[0].privacy_mode is True


@override_settings(ERROR_TRACKING_EVENT_PROPERTIES_REDIS_URL="redis://event-properties")
@patch("products.error_tracking.backend.temporal.lifecycle.event_properties.execute_hogql_query")
@patch("products.error_tracking.backend.temporal.lifecycle.event_properties.get_client")
def test_fetches_full_event_properties_from_valkey_without_clickhouse(
    get_client: MagicMock, execute_hogql_query: MagicMock
) -> None:
    inputs = _inputs("fingerprint")
    properties: dict[str, object] = {
        "$exception_list": [{"type": "TypeError", "value": "💥", "metadata": {"nested": [1, None, True]}}],
        "custom": {"large": "value", "number": 3.5},
    }
    get_client.return_value.get.return_value = json.dumps(properties, ensure_ascii=False).encode()

    assert fetch_event_properties(MagicMock(), inputs) == properties
    get_client.return_value.get.assert_called_once_with(error_tracking_event_properties_key(1, inputs.event_uuid))
    execute_hogql_query.assert_not_called()


@override_settings(ERROR_TRACKING_EVENT_PROPERTIES_REDIS_URL="redis://event-properties")
@patch("products.error_tracking.backend.temporal.lifecycle.event_properties.execute_hogql_query")
@patch("products.error_tracking.backend.temporal.lifecycle.event_properties.get_client")
def test_falls_back_to_clickhouse_when_valkey_payload_expired(
    get_client: MagicMock, execute_hogql_query: MagicMock
) -> None:
    inputs = _inputs("fingerprint")
    properties = {"$exception_list": [{"type": "TypeError", "value": "expired"}]}
    get_client.return_value.get.return_value = None
    execute_hogql_query.return_value = SimpleNamespace(results=[[json.dumps(properties)]])

    assert fetch_event_properties(MagicMock(), inputs) == properties
    execute_hogql_query.assert_called_once()


@pytest.mark.asyncio
async def test_only_notifies_for_an_issue_that_was_not_merged() -> None:
    alert_issue_ids: list[str] = []
    event_issue_ids: list[str] = []
    event_severities: dict[str, str | None] = {}
    signal_issue_ids: list[str] = []
    signal_attempts: dict[str, int] = {}
    inferred_issue_ids: list[str] = []
    tagged_severities: dict[str, str | None] = {}
    tagged_answers: dict[str, JevTagAnswers | None] = {}
    tagged_after_alert: set[str] = set()
    summary_issue_ids: list[str] = []
    alerted: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)
    summary_saw_alert: set[str] = set()
    reopened_alerts: list[IssueReopenedWorkflowInputs] = []
    reopened_events: list[IssueReopenedWorkflowInputs] = []
    reopened_signals: list[IssueReopenedWorkflowInputs] = []
    reopened_summaries: list[IssueReopenedWorkflowInputs] = []
    reopened_alerted = asyncio.Event()
    merge_target_tagged: list[IssueCreatedWorkflowInputs] = []
    changes: list[LifecycleChangeInputs] = []
    reopened_target = AutoMergeReopenedTarget(
        notification_id=str(uuid.uuid4()),
        issue_id=str(uuid.uuid4()),
        issue=LifecycleIssueSnapshot(
            name="TypeError",
            description="Something failed",
            status="active",
            created_at="2026-07-01T12:00:00Z",
            severity="high",
        ),
        assignee='{"type":"user","id":7}',
        previous_status="resolved",
    )

    @activity.defn(name="record_lifecycle_change_activity")
    async def record_change(inputs: LifecycleChangeInputs) -> None:
        changes.append(inputs)

    @activity.defn(name="generate_issue_created_embedding_activity")
    async def generate(inputs: IssueCreatedWorkflowInputs) -> IssueEmbeddingPreparationResult:
        if inputs.fingerprint == "embedding-unavailable":
            raise ApplicationError(
                "embedding unavailable",
                type=EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE,
            )
        return _embedding_preparation(inputs)

    @activity.defn(name="merge_issue_created_fingerprint_activity")
    async def merge(inputs: FingerprintEmbeddingResultInputs) -> FingerprintEmbeddingMergeResult:
        if inputs.fingerprint == "merged-into-resolved":
            return FingerprintEmbeddingMergeResult(merged_count=1, reopened_target=reopened_target)
        return FingerprintEmbeddingMergeResult(merged_count=int(inputs.fingerprint.startswith("merged")))

    @activity.defn(name="infer_issue_created_severity_activity")
    async def infer_severity(inputs: IssueCreatedWorkflowInputs) -> IssueSeverityInferenceResult:
        inferred_issue_ids.append(inputs.issue_id)
        if inputs.fingerprint == "inference-unavailable":
            raise ApplicationError("model unavailable", non_retryable=True)
        if inputs.fingerprint == "severity-changed":
            return IssueSeverityInferenceResult(
                resolved=True, stored_severity="low", skipped_reason=SeverityInferenceSkipReason.SEVERITY_CHANGED
            )
        if inputs.fingerprint == "severity-unmoved":
            return IssueSeverityInferenceResult(
                resolved=True, stored_severity=inputs.issue.severity, jev_tag_answers=TAG_ANSWERS
            )
        return IssueSeverityInferenceResult(resolved=True, stored_severity="critical", jev_tag_answers=TAG_ANSWERS)

    @activity.defn(name="tag_issue_created_activity")
    async def tag_issue(inputs: IssueCreatedWorkflowInputs) -> None:
        tagged_severities[inputs.issue_id] = inputs.issue.severity
        tagged_answers[inputs.issue_id] = inputs.jev_tag_answers
        await asyncio.wait_for(alerted[inputs.issue_id].wait(), timeout=10)
        tagged_after_alert.add(inputs.issue_id)
        if inputs.fingerprint == "tags-fail":
            raise ApplicationError("tag model unavailable", non_retryable=True)

    @activity.defn(name="tag_issue_created_merge_target_activity")
    async def tag_merge_target(inputs: IssueCreatedWorkflowInputs) -> None:
        if inputs.fingerprint == "merged-into-resolved":
            await asyncio.wait_for(reopened_alerted.wait(), timeout=10)
        merge_target_tagged.append(inputs)

    @activity.defn(name="dispatch_issue_created_alert_activity")
    async def dispatch_alert(inputs: IssueCreatedWorkflowInputs) -> None:
        alert_issue_ids.append(inputs.issue_id)
        alerted[inputs.issue_id].set()

    @activity.defn(name="generate_issue_created_summary_activity")
    async def generate_summary(inputs: IssueCreatedWorkflowInputs) -> str:
        summary_issue_ids.append(inputs.issue_id)
        if inputs.fingerprint == "summary-fails":
            raise ApplicationError("summary failed", non_retryable=True)
        if inputs.fingerprint == "summary-waits-for-alert":
            await asyncio.wait_for(alerted[inputs.issue_id].wait(), timeout=10)
            summary_saw_alert.add(inputs.issue_id)
        return "generated"

    @activity.defn(name="emit_issue_created_internal_event_activity")
    async def emit_event(inputs: IssueCreatedWorkflowInputs) -> None:
        event_issue_ids.append(inputs.issue_id)
        event_severities[inputs.issue_id] = inputs.issue.severity

    @activity.defn(name="dispatch_issue_reopened_alert_activity")
    async def dispatch_reopened_alert(inputs: IssueReopenedWorkflowInputs) -> None:
        reopened_alerts.append(inputs)
        reopened_alerted.set()

    @activity.defn(name="emit_issue_reopened_internal_event_activity")
    async def emit_reopened_event(inputs: IssueReopenedWorkflowInputs) -> None:
        reopened_events.append(inputs)

    @activity.defn(name="emit_issue_reopened_signal_activity")
    async def emit_reopened_signal(inputs: IssueReopenedWorkflowInputs) -> None:
        reopened_signals.append(inputs)

    @activity.defn(name="generate_issue_reopened_summary_activity")
    async def generate_reopened_summary(inputs: IssueReopenedWorkflowInputs) -> str:
        reopened_summaries.append(inputs)
        return "generated"

    @activity.defn(name="emit_issue_created_signal_activity")
    async def emit_signal(inputs: IssueCreatedWorkflowInputs) -> None:
        signal_attempts[inputs.issue_id] = signal_attempts.get(inputs.issue_id, 0) + 1
        if signal_attempts[inputs.issue_id] == 1:
            raise RuntimeError("transient signal failure")
        signal_issue_ids.append(inputs.issue_id)

    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        async with Worker(
            environment.client,
            task_queue=task_queue,
            workflows=[ErrorTrackingIssueCreatedWorkflow],
            activities=[
                generate,
                _persist_embedding,
                merge,
                infer_severity,
                tag_issue,
                tag_merge_target,
                dispatch_alert,
                generate_summary,
                emit_event,
                emit_signal,
                dispatch_reopened_alert,
                emit_reopened_event,
                emit_reopened_signal,
                generate_reopened_summary,
                record_change,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            merged_inputs = _inputs("merged")
            unmerged_inputs = _inputs("unmerged")
            embedding_unavailable_inputs = _inputs("embedding-unavailable")
            heuristic_inputs = dataclasses.replace(_inputs("heuristic"), severity_source=SeveritySource.HEURISTIC)
            rule_inputs = dataclasses.replace(_inputs("rule"), severity_source=SeveritySource.RULE)
            inference_unavailable_inputs = dataclasses.replace(
                _inputs("inference-unavailable"), severity_source=SeveritySource.HEURISTIC
            )
            severity_changed_inputs = dataclasses.replace(
                _inputs("severity-changed"), severity_source=SeveritySource.HEURISTIC
            )
            severity_unmoved_inputs = dataclasses.replace(
                _inputs("severity-unmoved"), severity_source=SeveritySource.HEURISTIC
            )
            for severity_inputs in (
                heuristic_inputs,
                rule_inputs,
                inference_unavailable_inputs,
                severity_changed_inputs,
                severity_unmoved_inputs,
            ):
                await environment.client.execute_workflow(
                    ErrorTrackingIssueCreatedWorkflow.run,
                    severity_inputs,
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                )
            summary_fails_inputs = _inputs("summary-fails")
            summary_waits_inputs = _inputs("summary-waits-for-alert")
            summary_results = [
                await environment.client.execute_workflow(
                    ErrorTrackingIssueCreatedWorkflow.run,
                    summary_inputs,
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                    execution_timeout=timedelta(minutes=1),
                )
                for summary_inputs in (summary_fails_inputs, summary_waits_inputs)
            ]
            reopened_inputs = _inputs("merged-into-resolved")
            merged_result = await environment.client.execute_workflow(
                ErrorTrackingIssueCreatedWorkflow.run,
                merged_inputs,
                id=str(uuid.uuid4()),
                task_queue=task_queue,
            )
            unmerged_result = await environment.client.execute_workflow(
                ErrorTrackingIssueCreatedWorkflow.run,
                unmerged_inputs,
                id=str(uuid.uuid4()),
                task_queue=task_queue,
            )
            embedding_unavailable_result = await environment.client.execute_workflow(
                ErrorTrackingIssueCreatedWorkflow.run,
                embedding_unavailable_inputs,
                id=str(uuid.uuid4()),
                task_queue=task_queue,
            )
            tags_fail_inputs = _inputs("tags-fail")
            tags_fail_result = await environment.client.execute_workflow(
                ErrorTrackingIssueCreatedWorkflow.run,
                tags_fail_inputs,
                id=str(uuid.uuid4()),
                task_queue=task_queue,
            )
            reopened_result = await environment.client.execute_workflow(
                ErrorTrackingIssueCreatedWorkflow.run,
                reopened_inputs,
                id=str(uuid.uuid4()),
                task_queue=task_queue,
            )

    assert merged_result == IssueCreatedWorkflowResult(merged=True)
    assert unmerged_result == IssueCreatedWorkflowResult(notified=True)
    assert tags_fail_result == IssueCreatedWorkflowResult(notified=True)
    assert embedding_unavailable_result == IssueCreatedWorkflowResult(
        notified=True,
        embedding_skipped_reason="embedding_service_unavailable",
    )
    severity_issue_ids = [
        heuristic_inputs.issue_id,
        rule_inputs.issue_id,
        inference_unavailable_inputs.issue_id,
        severity_changed_inputs.issue_id,
        severity_unmoved_inputs.issue_id,
    ]
    notified_issue_ids = [
        *severity_issue_ids,
        summary_fails_inputs.issue_id,
        summary_waits_inputs.issue_id,
        unmerged_inputs.issue_id,
        embedding_unavailable_inputs.issue_id,
        tags_fail_inputs.issue_id,
    ]
    # A failed or slow summary neither fails the workflow nor holds the alert, and a merged issue gets no summary.
    assert summary_results == [IssueCreatedWorkflowResult(notified=True)] * 2
    assert summary_saw_alert == {summary_waits_inputs.issue_id}
    assert summary_issue_ids == notified_issue_ids
    assert alert_issue_ids == notified_issue_ids
    assert event_issue_ids == notified_issue_ids
    assert signal_issue_ids == notified_issue_ids
    assert signal_attempts == dict.fromkeys(notified_issue_ids, 2)
    assert inferred_issue_ids == [
        heuristic_inputs.issue_id,
        inference_unavailable_inputs.issue_id,
        severity_changed_inputs.issue_id,
        severity_unmoved_inputs.issue_id,
    ]
    assert event_severities[heuristic_inputs.issue_id] == "critical"
    assert event_severities[rule_inputs.issue_id] == "high"
    assert event_severities[inference_unavailable_inputs.issue_id] == "high"
    assert event_severities[severity_changed_inputs.issue_id] == "low"
    assert event_severities[severity_unmoved_inputs.issue_id] == "high"
    # The tag step gets the tag answers that the severity step returned, whether or not the severity moved.
    # It gets none when the severity step did not run, failed, or returned none.
    assert {issue_id: answers for issue_id, answers in tagged_answers.items() if answers is not None} == {
        heuristic_inputs.issue_id: TAG_ANSWERS,
        severity_unmoved_inputs.issue_id: TAG_ANSWERS,
    }
    # Tags run after severity and the alert does not wait for them. A failed tag run still notifies. A merged
    # exception skips the tag step and runs the rules on its target issue, and the reopened alert does not wait for them.
    assert list(tagged_severities) == notified_issue_ids
    assert tagged_severities[heuristic_inputs.issue_id] == "critical"
    assert tagged_after_alert == set(notified_issue_ids)
    assert merge_target_tagged == [merged_inputs, reopened_inputs]

    # A merge onto a dormant issue notifies about the reopen, not about the source issue
    # that auto-merge just deleted.
    assert reopened_result == IssueCreatedWorkflowResult(merged=True, notified=True)
    expected_reopened = IssueReopenedWorkflowInputs(
        notification_id=reopened_target.notification_id,
        team_id=reopened_inputs.team_id,
        issue_id=reopened_target.issue_id,
        issue=reopened_target.issue,
        fingerprint=reopened_inputs.fingerprint,
        event_uuid=reopened_inputs.event_uuid,
        event_timestamp=reopened_inputs.event_timestamp,
        assignee=reopened_target.assignee,
        previous_status="resolved",
    )
    assert reopened_alerts == [expected_reopened]
    assert reopened_events == [expected_reopened]
    assert reopened_signals == [expected_reopened]
    assert reopened_summaries == [expected_reopened]

    # Only an issue that was not merged gets a created row; the dormant target gets the reopen row instead.
    assert [(change.kind, change.issue_id) for change in changes if change.kind == "created"] == [
        ("created", issue_id) for issue_id in notified_issue_ids
    ]
    assert [
        (change.issue_id, change.notification_id, change.previous_status)
        for change in changes
        if change.kind == "status_changed"
    ] == [(reopened_target.issue_id, reopened_target.notification_id, "resolved")]


@pytest.mark.parametrize(
    "patch_id,activity_name,fingerprint,expected_result",
    [
        (
            SUMMARY_ON_WRITE_PATCH,
            "generate_issue_created_summary_activity",
            "unmerged",
            IssueCreatedWorkflowResult(notified=True),
        ),
        (
            ISSUE_TAGS_PATCH,
            "tag_issue_created_activity",
            "unmerged",
            IssueCreatedWorkflowResult(notified=True),
        ),
        (
            MERGE_TARGET_TAGS_PATCH,
            "tag_issue_created_merge_target_activity",
            "merged",
            IssueCreatedWorkflowResult(merged=True),
        ),
        (
            CHANGE_LOG_PATCH,
            "record_lifecycle_change_activity",
            "unmerged",
            IssueCreatedWorkflowResult(notified=True),
        ),
    ],
)
@pytest.mark.asyncio
async def test_replays_a_history_recorded_before_a_patched_activity(
    monkeypatch: pytest.MonkeyPatch,
    patch_id: str,
    activity_name: str,
    fingerprint: str,
    expected_result: IssueCreatedWorkflowResult,
) -> None:
    @activity.defn(name="generate_issue_created_embedding_activity")
    async def generate(inputs: IssueCreatedWorkflowInputs) -> IssueEmbeddingPreparationResult:
        return _embedding_preparation(inputs)

    @activity.defn(name="merge_issue_created_fingerprint_activity")
    async def merge(inputs: FingerprintEmbeddingResultInputs) -> FingerprintEmbeddingMergeResult:
        return FingerprintEmbeddingMergeResult(merged_count=int(inputs.fingerprint == "merged"))

    @activity.defn(name="dispatch_issue_created_alert_activity")
    async def dispatch_alert(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="emit_issue_created_internal_event_activity")
    async def emit_event(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="emit_issue_created_signal_activity")
    async def emit_signal(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="generate_issue_created_summary_activity")
    async def generate_summary(_: IssueCreatedWorkflowInputs) -> str:
        return "generated"

    @activity.defn(name="tag_issue_created_activity")
    async def tag_issue(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="tag_issue_created_merge_target_activity")
    async def tag_merge_target(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="record_lifecycle_change_activity")
    async def record_change(_: LifecycleChangeInputs) -> None:
        return None

    original_patched = issue_created_workflow.workflow.patched

    def before_patch(requested: str) -> bool:
        return False if requested == patch_id else original_patched(requested)

    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        async with Worker(
            environment.client,
            task_queue=task_queue,
            workflows=[ErrorTrackingIssueCreatedWorkflow],
            activities=[
                generate,
                _persist_embedding,
                merge,
                dispatch_alert,
                emit_event,
                emit_signal,
                generate_summary,
                tag_issue,
                tag_merge_target,
                record_change,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with monkeypatch.context() as patched:
                patched.setattr(issue_created_workflow.workflow, "patched", before_patch)
                handle = await environment.client.start_workflow(
                    ErrorTrackingIssueCreatedWorkflow.run,
                    _inputs(fingerprint),
                    id=str(uuid.uuid4()),
                    task_queue=task_queue,
                    execution_timeout=timedelta(minutes=1),
                )
                assert await handle.result() == expected_result
                history = await handle.fetch_history()

    scheduled = [
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    ]
    assert activity_name not in scheduled
    await Replayer(
        workflows=[ErrorTrackingIssueCreatedWorkflow], workflow_runner=UnsandboxedWorkflowRunner()
    ).replay_workflow(history)


@pytest.mark.asyncio
async def test_replays_a_history_whose_severity_result_predates_tag_answers() -> None:
    @activity.defn(name="generate_issue_created_embedding_activity")
    async def generate(_: IssueCreatedWorkflowInputs) -> IssueEmbeddingPreparationResult:
        return IssueEmbeddingPreparationResult(team_exists=True)

    @activity.defn(name="infer_issue_created_severity_activity")
    async def infer_severity(_: IssueCreatedWorkflowInputs) -> IssueSeverityInferenceResult:
        return IssueSeverityInferenceResult(resolved=True, stored_severity="critical")

    @activity.defn(name="dispatch_issue_created_alert_activity")
    async def dispatch_alert(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="emit_issue_created_internal_event_activity")
    async def emit_event(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="emit_issue_created_signal_activity")
    async def emit_signal(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="generate_issue_created_summary_activity")
    async def generate_summary(_: IssueCreatedWorkflowInputs) -> str:
        return "generated"

    @activity.defn(name="tag_issue_created_activity")
    async def tag_issue(_: IssueCreatedWorkflowInputs) -> None:
        return None

    @activity.defn(name="record_lifecycle_change_activity")
    async def record_change(_: LifecycleChangeInputs) -> None:
        return None

    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        async with Worker(
            environment.client,
            task_queue=task_queue,
            workflows=[ErrorTrackingIssueCreatedWorkflow],
            activities=[
                generate,
                infer_severity,
                dispatch_alert,
                emit_event,
                emit_signal,
                generate_summary,
                tag_issue,
                record_change,
            ],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await environment.client.start_workflow(
                ErrorTrackingIssueCreatedWorkflow.run,
                dataclasses.replace(_inputs("unmerged"), severity_source=SeveritySource.HEURISTIC),
                id=str(uuid.uuid4()),
                task_queue=task_queue,
                execution_timeout=timedelta(minutes=1),
            )
            assert await handle.result() == IssueCreatedWorkflowResult(notified=True)
            history = await handle.fetch_history()

    severity_scheduled = {
        event.event_id
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name == "infer_issue_created_severity_activity"
    }
    (severity_result,) = [
        event.activity_task_completed_event_attributes.result.payloads[0]
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
        and event.activity_task_completed_event_attributes.scheduled_event_id in severity_scheduled
    ]
    recorded = json.loads(severity_result.data)
    replayer = Replayer(workflows=[ErrorTrackingIssueCreatedWorkflow], workflow_runner=UnsandboxedWorkflowRunner())
    for result_in_history in (
        # Written by an activity from before the result had tag answers.
        {key: value for key, value in recorded.items() if key != "jev_tag_answers"},
        # Written by an activity that has them, into a history that workflow code from before them recorded.
        # That code ignored the answers, so this history holds the commands it emitted.
        {**recorded, "jev_tag_answers": dataclasses.asdict(TAG_ANSWERS)},
    ):
        severity_result.data = json.dumps(result_in_history).encode()
        await replayer.replay_workflow(history)
