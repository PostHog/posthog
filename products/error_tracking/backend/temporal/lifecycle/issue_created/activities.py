import json
import threading
import dataclasses
from collections.abc import Callable
from datetime import UTC
from typing import TYPE_CHECKING

from django.conf import settings
from django.utils.dateparse import parse_datetime

import httpx
import requests
import structlog
import posthoganalytics
from prometheus_client import Counter
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.api.embedding_worker import generate_embedding
from posthog.dataclasses import frozen
from posthog.kafka_client.routing import producer_scope
from posthog.kafka_client.topics import KAFKA_DOCUMENT_EMBEDDINGS_TOPIC
from posthog.llm.gateway_client import GatewayNotConfiguredError
from posthog.models import Team
from posthog.temporal.common.activity_context import current_activity_attempt
from posthog.temporal.common.errors import NonReportableApplicationError
from posthog.temporal.common.posthog_client import is_expected_activity_failure
from posthog.temporal.common.scoped import scoped_temporal
from posthog.temporal.common.utils import close_db_connections
from posthog.temporal.common.worker import DEFAULT_MAX_CONCURRENT_TASKS

from products.error_tracking.backend.logic.issue_tags.enabled import enabled_jev_tag_definitions
from products.error_tracking.backend.logic.issue_tags.jev_questions import build_jev_questions, read_jev_answers
from products.error_tracking.backend.logic.issue_tags.registry import IssueTagDefinition
from products.error_tracking.backend.logic.issue_tags.taggers.base import JevTagAnswers
from products.error_tracking.backend.logic.severity_inference import (
    SEVERITY_INFERENCE_MAX_TOKENS,
    apply_inferred_severity,
    ask_severity,
    build_exception_state,
    read_severity,
    severity_inference_enabled,
)
from products.error_tracking.backend.temporal.fingerprint_embedding_result.activities import merge_similar_fingerprints
from products.error_tracking.backend.temporal.fingerprint_embedding_result.types import (
    FingerprintEmbeddingMergeResult,
    FingerprintEmbeddingResultInputs,
)
from products.error_tracking.backend.temporal.lifecycle.event_properties import (
    IssueCreatedEventNotFoundError,
    fetch_event_properties,
)
from products.error_tracking.backend.temporal.lifecycle.issue_created.types import (
    EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE,
    ISSUE_TAGS_UNAVAILABLE_ERROR_TYPE,
    SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE,
    GeneratedIssueEmbedding,
    IssueCreatedWorkflowInputs,
    IssueEmbeddingPreparationResult,
    IssueSeverityInferenceResult,
    IssueTaggerOutcome,
    SeverityInferenceSkipReason,
)
from products.error_tracking.backend.temporal.lifecycle.rendering import render_stacktrace
from products.error_tracking.backend.temporal.lifecycle.side_effects import (
    KAFKA_DELIVERY_TIMEOUT_SECONDS,
    dispatch_issue_lifecycle_alert,
    emit_issue_lifecycle_signal,
    produce_issue_lifecycle_internal_event,
)
from products.error_tracking.backend.temporal.lifecycle.summary_worker import generate_summary_on_worker
from products.ml_inference.backend.facade.contracts import (
    ChoiceAnswer,
    DecisionGatewayError,
    DecisionGatewayUnreachableError,
    DecisionsDisabledError,
)

if TYPE_CHECKING:
    from products.error_tracking.backend.logic.issue_summaries import IssueSummaryOutcome
    from products.error_tracking.backend.logic.issue_tags.runner import IssueTaggingSkipReason, TaggerRun

logger = structlog.get_logger(__name__)

EMBEDDING_MODEL = "text-embedding-3-large-3072"
EMBEDDING_RENDERING = "type_message_and_stack"
EMBEDDING_MAX_TOKENS = 7000

ERROR_TRACKING_SEVERITY_INFERENCE_OUTCOMES = Counter(
    "error_tracking_issue_created_severity_inference_total",
    "Issue-created severity inference attempts by outcome and by the severity stored afterwards",
    labelnames=("outcome", "severity"),
)
# A tag run holds an activity slot for its whole model call, and this worker also delivers alerts.
# Tags get an eighth of the slots, beside the quarter that summaries get.
ISSUE_TAG_WORKER_SLOTS = threading.BoundedSemaphore(
    max(1, (settings.MAX_CONCURRENT_ACTIVITIES or DEFAULT_MAX_CONCURRENT_TASKS) // 8)
)
# Rule runs on merge targets block on event reads, so they get their own eighth. A slow Jev run then cannot hold them.
MERGE_TARGET_TAG_WORKER_SLOTS = threading.BoundedSemaphore(
    max(1, (settings.MAX_CONCURRENT_ACTIVITIES or DEFAULT_MAX_CONCURRENT_TASKS) // 8)
)
ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES = Counter(
    "error_tracking_issue_created_tagger_total",
    "Issue-created tagger runs by tagger and outcome. Runs skipped before any tagger starts have tagger none",
    labelnames=("tagger", "outcome"),
)
ERROR_TRACKING_MERGE_TARGET_TAGGER_OUTCOMES = Counter(
    "error_tracking_issue_created_merge_target_tagger_total",
    "Rule runs on the issue that a new exception merged into at creation, by tagger and outcome",
    labelnames=("tagger", "outcome"),
)
ERROR_TRACKING_EMBEDDING_UNAVAILABLE = Counter(
    "error_tracking_issue_created_embedding_unavailable_total",
    "Issue-created embedding attempts that failed because the embedding service was unavailable",
    labelnames=("reason",),
)


def _embedding_skip_reason(event_properties: dict[str, object]) -> str | None:
    fingerprint_record = event_properties.get("$exception_fingerprint_record")
    if isinstance(fingerprint_record, list):
        for value in fingerprint_record:
            if not isinstance(value, dict):
                continue
            record_type = value.get("type")
            if record_type == "manual":
                return "manual_fingerprint"
            if record_type == "custom":
                return "custom_grouping_rule"

    return None


def _embedding_unavailable_error(inputs: IssueCreatedWorkflowInputs, reason: str, message: str) -> ApplicationError:
    # A short embedding-service outage is expected and already tolerated — the workflow retries then
    # fails open. Log and count it here so the outage is still observable, but leave capture to the
    # caller, which does not surface this as an error-tracking issue.
    ERROR_TRACKING_EMBEDDING_UNAVAILABLE.labels(reason=reason).inc()
    logger.warning(
        "error_tracking_issue_created_embedding_unavailable",
        team_id=inputs.team_id,
        issue_id=inputs.issue_id,
        reason=reason,
    )
    return ApplicationError(message, type=EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE)


def _prepare_issue_created_embedding(inputs: IssueCreatedWorkflowInputs) -> IssueEmbeddingPreparationResult:
    try:
        team = Team.objects.get(id=inputs.team_id)
    except Team.DoesNotExist:
        return IssueEmbeddingPreparationResult(team_exists=False)

    if not team.organization.is_ai_data_processing_approved:
        return IssueEmbeddingPreparationResult(
            team_exists=True,
            skipped_reason="ai_data_processing_not_approved",
        )

    event_properties = fetch_event_properties(team, inputs)
    skipped_reason = _embedding_skip_reason(event_properties)
    if skipped_reason is not None:
        return IssueEmbeddingPreparationResult(team_exists=True, skipped_reason=skipped_reason)

    content = render_stacktrace(event_properties, EMBEDDING_MAX_TOKENS)
    try:
        response = generate_embedding(team, content, model=EMBEDDING_MODEL, no_truncate=True, timeout=60)
    except (requests.RequestException, httpx.HTTPError) as error:
        status_code = getattr(getattr(error, "response", None), "status_code", None)
        if status_code is not None and status_code < 500 and status_code != 429:
            raise ApplicationError(
                f"Embedding service rejected the request with status {status_code}",
                type="EmbeddingRequestRejected",
                non_retryable=True,
            ) from error
        raise _embedding_unavailable_error(inputs, "transport", "Embedding service is unavailable") from error
    except (KeyError, TypeError) as error:
        raise _embedding_unavailable_error(
            inputs, "invalid_response", "Embedding service returned an invalid response"
        ) from error
    return IssueEmbeddingPreparationResult(
        team_exists=True,
        embedding=GeneratedIssueEmbedding(
            merge_inputs=FingerprintEmbeddingResultInputs(
                team_id=inputs.team_id,
                fingerprint=inputs.fingerprint,
                rendering=EMBEDDING_RENDERING,
                timestamp=inputs.issue.created_at,
                model_name=EMBEDDING_MODEL,
                embedding=response.embedding,
                source_issue_id=inputs.issue_id,
                event_uuid=inputs.event_uuid,
                event_timestamp=inputs.event_timestamp,
                content=content,
            ),
            content=content,
        ),
    )


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def generate_issue_created_embedding_activity(
    inputs: IssueCreatedWorkflowInputs,
) -> IssueEmbeddingPreparationResult:
    # capture_exceptions=False, then capture genuine failures explicitly below: a brief embedding-service
    # outage is expected and already tolerated (the workflow retries then fails open, tracked by the
    # error_tracking_issue_created_embedding_fail_open metric), so auto-capturing every retry turned a
    # short blip into a burst of noisy error-tracking issues. Real bugs are still surfaced.
    try:
        return _prepare_issue_created_embedding(inputs)
    except Exception as error:
        if not is_expected_activity_failure(error):
            posthoganalytics.capture_exception(error)
        raise


def _severity_state(inputs: IssueCreatedWorkflowInputs) -> str | SeverityInferenceSkipReason:
    """Build the text the model reads, or say why this issue is not eligible."""
    if not severity_inference_enabled(inputs.team_id):
        return SeverityInferenceSkipReason.DISABLED
    try:
        team = Team.objects.select_related("organization").get(id=inputs.team_id)
    except Team.DoesNotExist:
        return SeverityInferenceSkipReason.TEAM_MISSING
    if not team.organization.is_ai_data_processing_approved:
        return SeverityInferenceSkipReason.AI_DATA_PROCESSING_NOT_APPROVED

    event_properties = fetch_event_properties(team, inputs)
    stacktrace = render_stacktrace(event_properties, SEVERITY_INFERENCE_MAX_TOKENS)
    if not stacktrace:
        return SeverityInferenceSkipReason.NO_EXCEPTION
    return build_exception_state(stacktrace, event_properties)


def _decision_error_skip_reason(inputs: IssueCreatedWorkflowInputs, error: Exception) -> SeverityInferenceSkipReason:
    """Skip on a failure that a retry cannot fix. Raise a retryable error on a transient one."""
    match error:
        case DecisionsDisabledError() | GatewayNotConfiguredError():
            return SeverityInferenceSkipReason.DECISIONS_UNAVAILABLE
        case DecisionGatewayUnreachableError():
            raise ApplicationError(
                "Severity model is unreachable", type=SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE
            ) from error
        case DecisionGatewayError(status_code=status_code) if status_code == 429 or status_code >= 500:
            raise ApplicationError(
                f"Severity model returned status {status_code}", type=SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE
            ) from error
        case DecisionGatewayError(status_code=status_code):
            logger.warning(
                "error_tracking_severity_inference_rejected",
                team_id=inputs.team_id,
                issue_id=inputs.issue_id,
                status_code=status_code,
            )
            return SeverityInferenceSkipReason.GATEWAY_REJECTED
    raise error


# The request that holds tag questions and the severity-only request that can follow it share one activity attempt.
# Their time limits add up to less than the attempt's start-to-close timeout, so the severity-only request can always
# finish. When the first request runs out of time, the retry asks for the severity alone, and it fits in what is left
# of the activity's schedule-to-close timeout.
TAG_QUESTIONS_REQUEST_TIMEOUT_SECONDS = 10.0
SEVERITY_FALLBACK_TIMEOUT_SECONDS = 20.0


@frozen
class _SeverityDecision:
    severity: ChoiceAnswer | None
    # None when no request that held tag questions was answered.
    jev_tag_answers: JevTagAnswers | None


def _severity_request_tag_definitions(inputs: IssueCreatedWorkflowInputs) -> tuple[IssueTagDefinition, ...]:
    """The tags whose questions ride in the severity request. Empty when the request asks for the severity alone."""
    # A retry asks for the severity alone. A tag question that makes the model fail or run out of time then costs
    # the issue one attempt, and not its severity.
    if current_activity_attempt() > 1:
        return ()
    try:
        return enabled_jev_tag_definitions(inputs.team_id)
    except Exception as error:
        # Alerts wait for this activity and tags are best effort, so a failed read of the rules must not fail it.
        logger.warning(
            "error_tracking_severity_inference_tag_questions_unavailable",
            team_id=inputs.team_id,
            issue_id=inputs.issue_id,
            # The message can quote a rule's question, so it stays out of the log.
            error_type=type(error).__name__,
        )
        return ()


def _decide_severity(inputs: IssueCreatedWorkflowInputs, state: str) -> _SeverityDecision:
    """Ask the decision model for the severity, with the team's tag questions in the same request.

    A tag question must not cost the issue its severity. So when the gateway rejects the request that held tag
    questions, or its answer names no severity, ask again for the severity alone. A transient failure raises, and
    Temporal retries the activity.
    """
    definitions = _severity_request_tag_definitions(inputs)
    if not definitions:
        return _SeverityDecision(
            severity=read_severity(inputs.team_id, ask_severity(inputs.team_id, state)), jev_tag_answers=None
        )
    jev_tag_answers = None
    try:
        result = ask_severity(
            inputs.team_id,
            state,
            extra_questions=build_jev_questions(definitions),
            timeout_seconds=TAG_QUESTIONS_REQUEST_TIMEOUT_SECONDS,
        )
    except DecisionGatewayError as error:
        if error.status_code == 429 or error.status_code >= 500:
            # The retry error is reported to error tracking with its cause. The gateway's response body can quote
            # the request, which holds the team's tag questions, so the cause keeps the status and drops the body.
            raise DecisionGatewayError(error.status_code, "response to a request with tag questions") from None
        logger.warning(
            "error_tracking_severity_inference_tag_questions_rejected",
            team_id=inputs.team_id,
            issue_id=inputs.issue_id,
            status_code=error.status_code,
        )
    else:
        jev_tag_answers = read_jev_answers(inputs.team_id, definitions, result)
        severity = read_severity(inputs.team_id, result)
        if severity is not None:
            return _SeverityDecision(severity=severity, jev_tag_answers=jev_tag_answers)
    result = ask_severity(inputs.team_id, state, timeout_seconds=SEVERITY_FALLBACK_TIMEOUT_SECONDS)
    return _SeverityDecision(severity=read_severity(inputs.team_id, result), jev_tag_answers=jev_tag_answers)


def _apply_severity_answer(
    inputs: IssueCreatedWorkflowInputs, answer: ChoiceAnswer | None
) -> IssueSeverityInferenceResult:
    if answer is None:
        return IssueSeverityInferenceResult(skipped_reason=SeverityInferenceSkipReason.UNEXPECTED_ANSWER)

    logger.info(
        "error_tracking_severity_inferred",
        team_id=inputs.team_id,
        issue_id=inputs.issue_id,
        severity=answer.choice,
        confidence=answer.confidence,
        ingestion_severity=inputs.issue.severity,
        ingestion_severity_source=inputs.severity_source,
    )
    if answer.choice == inputs.issue.severity:
        return IssueSeverityInferenceResult(resolved=True, stored_severity=answer.choice)
    write = apply_inferred_severity(
        inputs.team_id, inputs.issue_id, expected=inputs.issue.severity, inferred=answer.choice
    )
    return IssueSeverityInferenceResult(
        resolved=True,
        stored_severity=write.stored_severity,
        skipped_reason=None if write.applied else SeverityInferenceSkipReason.SEVERITY_CHANGED,
    )


def _infer_issue_created_severity(inputs: IssueCreatedWorkflowInputs) -> IssueSeverityInferenceResult:
    state = _severity_state(inputs)
    if isinstance(state, SeverityInferenceSkipReason):
        return IssueSeverityInferenceResult(skipped_reason=state)
    try:
        decision = _decide_severity(inputs, state)
    except (
        DecisionsDisabledError,
        GatewayNotConfiguredError,
        DecisionGatewayError,
        DecisionGatewayUnreachableError,
    ) as error:
        return IssueSeverityInferenceResult(skipped_reason=_decision_error_skip_reason(inputs, error))
    # The tag answers do not depend on what becomes of the severity answer, so every outcome carries them.
    return dataclasses.replace(
        _apply_severity_answer(inputs, decision.severity), jev_tag_answers=decision.jev_tag_answers
    )


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def infer_issue_created_severity_activity(inputs: IssueCreatedWorkflowInputs) -> IssueSeverityInferenceResult:
    ingestion_severity = inputs.issue.severity or "none"
    try:
        result = _infer_issue_created_severity(inputs)
    except ApplicationError as error:
        if error.type == SEVERITY_INFERENCE_UNAVAILABLE_ERROR_TYPE:
            ERROR_TRACKING_SEVERITY_INFERENCE_OUTCOMES.labels(outcome="unavailable", severity=ingestion_severity).inc()
        elif not is_expected_activity_failure(error):
            posthoganalytics.capture_exception(error)
        raise
    except Exception as error:
        if not is_expected_activity_failure(error):
            posthoganalytics.capture_exception(error)
        raise
    ERROR_TRACKING_SEVERITY_INFERENCE_OUTCOMES.labels(
        outcome=result.skipped_reason or "inferred", severity=result.stored_severity or ingestion_severity
    ).inc()
    return result


def _tagger_outcome(inputs: IssueCreatedWorkflowInputs, run: "TaggerRun") -> IssueTaggerOutcome:
    """Name the outcome of one tagger run. `unavailable` is a transient gateway failure that a retry can fix."""
    match run.error:
        case None:
            return IssueTaggerOutcome.ANSWERED
        case DecisionsDisabledError() | GatewayNotConfiguredError():
            return IssueTaggerOutcome.DECISIONS_UNAVAILABLE
        case DecisionGatewayUnreachableError():
            return IssueTaggerOutcome.UNAVAILABLE
        case DecisionGatewayError(status_code=status_code) if status_code == 429 or status_code >= 500:
            return IssueTaggerOutcome.UNAVAILABLE
        case DecisionGatewayError(status_code=status_code):
            logger.warning(
                "error_tracking_issue_tagger_rejected",
                team_id=inputs.team_id,
                issue_id=inputs.issue_id,
                tagger=run.source,
                status_code=status_code,
            )
            return IssueTaggerOutcome.GATEWAY_REJECTED
    return IssueTaggerOutcome.FAILED


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def tag_issue_created_activity(inputs: IssueCreatedWorkflowInputs) -> None:
    # The runner imports the lifecycle rendering module, whose package imports this module.
    from products.error_tracking.backend.logic.issue_tags.runner import run_issue_taggers  # noqa: PLC0415

    _tag_issue_created(
        inputs,
        ISSUE_TAG_WORKER_SLOTS,
        ERROR_TRACKING_ISSUE_TAGGER_OUTCOMES,
        lambda load_event_properties: run_issue_taggers(
            inputs.team_id, inputs.issue_id, load_event_properties, jev_tag_answers=inputs.jev_tag_answers
        ),
    )


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def tag_issue_created_merge_target_activity(inputs: IssueCreatedWorkflowInputs) -> None:
    # The runner imports the lifecycle rendering module, whose package imports this module.
    from products.error_tracking.backend.logic.issue_tags.runner import run_rule_tagger_on_merge_target  # noqa: PLC0415

    _tag_issue_created(
        inputs,
        MERGE_TARGET_TAG_WORKER_SLOTS,
        ERROR_TRACKING_MERGE_TARGET_TAGGER_OUTCOMES,
        lambda load_event_properties: run_rule_tagger_on_merge_target(
            inputs.team_id, inputs.fingerprint, load_event_properties
        ),
    )


def _tag_issue_created(
    inputs: IssueCreatedWorkflowInputs,
    slots: threading.BoundedSemaphore,
    outcomes: Counter,
    run_taggers: Callable[[Callable[[Team], dict[str, object]]], "tuple[TaggerRun, ...] | IssueTaggingSkipReason"],
) -> None:
    # Skip instead of wait, because a waiting activity still holds its slot. The issue then gets no tags.
    if not slots.acquire(blocking=False):
        logger.warning("error_tracking_issue_tags_worker_busy", team_id=inputs.team_id, issue_id=inputs.issue_id)
        outcomes.labels(tagger="none", outcome=IssueTaggerOutcome.WORKER_BUSY).inc()
        return
    try:
        _run_taggers(inputs, outcomes, run_taggers)
    finally:
        slots.release()


def _run_taggers(
    inputs: IssueCreatedWorkflowInputs,
    outcomes: Counter,
    run_taggers: Callable[[Callable[[Team], dict[str, object]]], "tuple[TaggerRun, ...] | IssueTaggingSkipReason"],
) -> None:
    # The runner imports the lifecycle rendering module, whose package imports this module.
    from products.error_tracking.backend.logic.issue_tags.runner import IssueTaggingSkipReason  # noqa: PLC0415

    try:
        result = run_taggers(lambda team: fetch_event_properties(team, inputs))
    except IssueCreatedEventNotFoundError:
        # Tags are best effort, so a missing event skips them without a retry or an error tracking report.
        outcomes.labels(tagger="none", outcome=IssueTaggerOutcome.EVENT_MISSING).inc()
        return
    if isinstance(result, IssueTaggingSkipReason):
        outcomes.labels(tagger="none", outcome=result).inc()
        return

    run_outcomes = [(run, _tagger_outcome(inputs, run)) for run in result]
    for run, outcome in run_outcomes:
        outcomes.labels(tagger=run.source, outcome=outcome).inc()
    # A retry runs every tagger again. An unchanged answer writes no activity log row.
    for run, outcome in run_outcomes:
        if outcome == IssueTaggerOutcome.UNAVAILABLE:
            raise NonReportableApplicationError(
                "Tag model is unavailable", type=ISSUE_TAGS_UNAVAILABLE_ERROR_TYPE
            ) from run.error
        if outcome == IssueTaggerOutcome.FAILED and run.error is not None:
            raise run.error


def _generate_issue_created_summary(inputs: IssueCreatedWorkflowInputs) -> "IssueSummaryOutcome":
    # issue_summaries imports the lifecycle rendering module, whose package imports this module.
    from products.error_tracking.backend.logic.issue_summaries import (  # noqa: PLC0415
        IssueSummaryOutcome,
        IssueSummaryTrigger,
        generate_issue_summary_from_event,
    )

    outcome = generate_summary_on_worker(
        inputs.team_id,
        inputs.issue_id,
        IssueSummaryTrigger.WRITE,
        lambda: generate_issue_summary_from_event(
            inputs.team_id, inputs.issue_id, lambda team: fetch_event_properties(team, inputs)
        ),
    )
    # Creation is the only time a summary is written, so a model failure raises to get a Temporal retry.
    # Generation already reported the model error, so the retry error stays out of error tracking.
    if outcome == IssueSummaryOutcome.MODEL_ERROR:
        raise NonReportableApplicationError("Issue summary model call failed", type="IssueSummaryModelError")
    return outcome


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def generate_issue_created_summary_activity(inputs: IssueCreatedWorkflowInputs) -> str:
    # Output failures return an outcome. An exception here is a model or infrastructure failure, and Temporal retries it.
    return _generate_issue_created_summary(inputs).value


# The three activities below add no properties of their own, so the shared activity interceptor
# is the better reporter: it knows which failures are expected.
@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def persist_issue_created_embedding_activity(inputs: GeneratedIssueEmbedding) -> None:
    merge_inputs = inputs.merge_inputs
    timestamp = parse_datetime(merge_inputs.timestamp)
    if timestamp is None:
        raise ValueError(f"Invalid issue creation timestamp: {merge_inputs.timestamp}")
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)

    payload = {
        "team_id": merge_inputs.team_id,
        "product": "error_tracking",
        "document_type": "fingerprint",
        "model_name": merge_inputs.model_name,
        "rendering": merge_inputs.rendering,
        "document_id": merge_inputs.fingerprint,
        "timestamp": timestamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "embedding": merge_inputs.embedding,
        "content": inputs.content,
        "metadata": json.dumps({}),
    }

    with producer_scope(
        topic=KAFKA_DOCUMENT_EMBEDDINGS_TOPIC, flush_timeout=KAFKA_DELIVERY_TIMEOUT_SECONDS
    ) as producer:
        result = producer.produce(topic=KAFKA_DOCUMENT_EMBEDDINGS_TOPIC, data=payload)
    result.get(timeout=0)


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def merge_issue_created_fingerprint_activity(
    inputs: FingerprintEmbeddingResultInputs,
) -> FingerprintEmbeddingMergeResult:
    return merge_similar_fingerprints(
        inputs,
        activity_name="merge_issue_created_fingerprint_activity",
        workflow_name="error-tracking-issue-created",
    )


@activity.defn
@posthoganalytics.scoped(capture_exceptions=False)
@close_db_connections
def dispatch_issue_created_alert_activity(inputs: IssueCreatedWorkflowInputs) -> None:
    dispatch_issue_lifecycle_alert(
        inputs,
        event="$error_tracking_issue_created",
        exception_timestamp=inputs.event_timestamp,
        humanize_status=False,
    )


@activity.defn
@posthoganalytics.scoped()
@close_db_connections
def emit_issue_created_internal_event_activity(inputs: IssueCreatedWorkflowInputs) -> None:
    produce_issue_lifecycle_internal_event(
        inputs,
        event="$error_tracking_issue_created",
        exception_timestamp=inputs.event_timestamp,
        humanize_status=False,
    )


@activity.defn
@scoped_temporal()
@close_db_connections
async def emit_issue_created_signal_activity(inputs: IssueCreatedWorkflowInputs) -> None:
    await emit_issue_lifecycle_signal(
        inputs,
        source_type="issue_created",
        preamble="New error tracking issue created - this particular exception was observed for the first time",
        event="$error_tracking_issue_created",
        exception_timestamp=inputs.event_timestamp,
        humanize_status=False,
    )


ACTIVITIES = [
    dispatch_issue_created_alert_activity,
    generate_issue_created_embedding_activity,
    persist_issue_created_embedding_activity,
    merge_issue_created_fingerprint_activity,
    infer_issue_created_severity_activity,
    tag_issue_created_activity,
    tag_issue_created_merge_target_activity,
    emit_issue_created_internal_event_activity,
    emit_issue_created_signal_activity,
    generate_issue_created_summary_activity,
]
