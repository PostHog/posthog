import json
from datetime import timedelta
from typing import Any, NotRequired, Required, TypedDict

from django.conf import settings

import structlog
import temporalio
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError

from posthog.temporal.ai_observability.evaluation_errors import (
    application_error_details,
    get_evaluation_error_spec,
    is_terminal_user_error_result,
    status_reason_detail_for_terminal_user_error,
    terminal_user_error_result_from_application_error,
)
from posthog.temporal.ai_observability.evaluation_event_io import GENERATION_NOT_FOUND_RETRY_WINDOW, extract_event_tools
from posthog.temporal.ai_observability.evaluation_hog import execute_hog_eval_activity, run_hog_eval
from posthog.temporal.ai_observability.evaluation_llm_judge import (
    DEFAULT_JUDGE_MODEL,
    LLM_JUDGE_RETRY_POLICY,
    BooleanEvalResult,
    BooleanWithNAEvalResult,
    ExecuteLLMJudgeInputs,
    backfill_retry_policy,
    backfill_timeout,
    build_system_prompt,
    execute_llm_judge_activity,
    get_output_type_config,
)
from posthog.temporal.ai_observability.evaluation_sentiment import execute_sentiment_eval_activity
from posthog.temporal.ai_observability.evaluation_types import GENERATION_NOT_FOUND, EvaluationActivityResult
from posthog.temporal.ai_observability.evaluation_workflow_activities import (
    EMIT_EVALUATION_EVENT_FAILED_ERROR_TYPE,
    EmitEvaluationEventInputs,
    EmitInternalTelemetryInputs,
    RunEvaluationInputs,
    RunLocalEvaluationInputs,
    SendEvaluationDisabledEmailInputs,
    disable_evaluation_activity,
    emit_evaluation_event_activity,
    emit_internal_telemetry_activity,
    fetch_evaluation_activity,
    run_local_evaluation_activity,
    send_evaluation_disabled_email_activity,
    update_key_state_activity,
)
from posthog.temporal.ai_observability.metrics import increment_errors
from posthog.temporal.ai_observability.team_capture import (
    EMIT_EVENT_RETRY_POLICY,
    HYDRATING_EMIT_SCHEDULE_TO_CLOSE_TIMEOUT,
    HYDRATING_EMIT_START_TO_CLOSE_TIMEOUT,
)
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.errors import NonReportableApplicationError

from products.ai_observability.backend.models.provider_keys import LLMProviderKey
from products.signals.backend.facade.temporal import (
    EmitEvalSignalInputs,
    EmitEvalSignalWorkflow,
    emit_eval_signal_activity,
)

logger = structlog.get_logger(__name__)

__all__ = [
    "BooleanEvalResult",
    "BooleanWithNAEvalResult",
    "DEFAULT_JUDGE_MODEL",
    "EmitEvaluationEventInputs",
    "EmitInternalTelemetryInputs",
    "ExecuteLLMJudgeInputs",
    "EvaluationActivityResult",
    "RunEvaluationInputs",
    "RunEvaluationWorkflow",
    "RunLocalEvaluationInputs",
    "SendEvaluationDisabledEmailInputs",
    "WorkflowResult",
    "build_system_prompt",
    "disable_evaluation_activity",
    "emit_evaluation_event_activity",
    "emit_internal_telemetry_activity",
    "execute_hog_eval_activity",
    "execute_llm_judge_activity",
    "execute_sentiment_eval_activity",
    "extract_event_tools",
    "fetch_evaluation_activity",
    "get_output_type_config",
    "handle_llm_judge_activity_error",
    "handle_terminal_user_error_result",
    "run_hog_eval",
    "run_local_evaluation_activity",
    "send_evaluation_disabled_email_activity",
    "update_key_state_activity",
]


class WorkflowResult(TypedDict, total=False):
    """Result returned by `RunEvaluationWorkflow.run`."""

    evaluation_id: Required[str]
    evaluation_type: Required[str]
    skipped: Required[bool]
    verdict: NotRequired[bool | None]
    score: NotRequired[float]
    categories: NotRequired[list[str]]
    reasoning: NotRequired[str]
    is_byok: NotRequired[bool]
    skip_reason: NotRequired[str]
    message: NotRequired[str]


def build_skipped_workflow_result(
    *, evaluation: dict[str, Any], evaluation_type: str, skip_reason: str, message: str | None = None
) -> WorkflowResult:
    result: WorkflowResult = {
        "skipped": True,
        "skip_reason": skip_reason,
        "evaluation_id": evaluation["id"],
        "evaluation_type": evaluation_type,
    }
    if message is not None:
        result["message"] = message
    if evaluation.get("output_type") not in ("numeric", "categorical"):
        result["verdict"] = None
    return result


async def handle_llm_judge_activity_error(
    e: temporalio.exceptions.ActivityError, evaluation: dict[str, Any], evaluation_type: str
) -> WorkflowResult | None:
    """Workflow-side handling of terminal LLM judge errors, shared by the single-event and
    trace-level workflows. Must run inside a workflow context.

    For skippable terminal errors, disables the evaluation and sends notification emails where
    appropriate, then returns a skip WorkflowResult the caller should return as-is. For
    provider-key API errors, records the key state and returns None. Returns None for anything
    else — the caller must re-raise.
    """
    if not (isinstance(e.cause, ApplicationError) and e.cause.details):
        return None

    details = application_error_details(e.cause)
    error_type = details.get("error_type")

    terminal_result = terminal_user_error_result_from_application_error(
        e.cause,
        allows_na=(evaluation.get("output_config") or {}).get("allows_na", False),
        output_type=evaluation.get("output_type", "boolean"),
    )
    if terminal_result is not None:
        return await handle_terminal_user_error_result(
            evaluation=evaluation,
            evaluation_type=evaluation_type,
            result=terminal_result,
        )

    if error_type == "parse_error":
        return build_skipped_workflow_result(
            evaluation=evaluation, evaluation_type=evaluation_type, skip_reason=error_type, message=e.cause.message
        )

    key_id = details.get("key_id")
    if key_id and error_type in ("auth_error", "permission_error", "quota_error", "rate_limit"):
        new_state = LLMProviderKey.State.INVALID if error_type == "auth_error" else LLMProviderKey.State.ERROR
        await temporalio.workflow.execute_activity(
            update_key_state_activity,
            args=[key_id, new_state, e.cause.message],
            schedule_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
    return None


async def handle_terminal_user_error_result(
    *,
    evaluation: dict[str, Any],
    evaluation_type: str,
    result: EvaluationActivityResult,
) -> WorkflowResult:
    """Workflow-side handling of a terminal user error surfaced as an activity result, shared by
    the single-event and trace-level workflows. Must run inside a workflow context. Disables the
    evaluation where the error spec calls for it, records provider-key state, sends the
    appropriate notification email, and returns the skip WorkflowResult the caller should return.
    """
    skip_reason = result.get("skip_reason", "terminal_user_error")
    spec = get_evaluation_error_spec(
        str(skip_reason) if skip_reason else None,
        is_byok=bool(result.get("is_byok", False)),
    )
    status_reason = result.get("status_reason")
    disabled_evaluation = False
    if status_reason:
        reasoning = result.get("reasoning")
        status_reason_detail = (
            status_reason_detail_for_terminal_user_error(
                spec,
                reasoning if isinstance(reasoning, str) else None,
            )
            if spec
            else None
        )
        disabled_evaluation = await temporalio.workflow.execute_activity(
            disable_evaluation_activity,
            args=[evaluation["id"], evaluation["team_id"], status_reason, status_reason_detail],
            schedule_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

    key_id = result.get("key_id")
    provider_key_state = result.get("provider_key_state")
    if key_id and provider_key_state:
        await temporalio.workflow.execute_activity(
            update_key_state_activity,
            args=[str(key_id), provider_key_state, result["reasoning"]],
            schedule_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )

    dedupe_disabled_email = temporalio.workflow.patched("eval-disabled-email-on-disable-transition")
    should_send_disabled_email = (
        spec is not None
        and spec.disables_evaluation
        and bool(status_reason)
        and (disabled_evaluation or not dedupe_disabled_email)
        and temporalio.workflow.patched("eval-disabled-email")
    )
    if should_send_disabled_email:
        assert spec is not None
        email_status_reason = str(status_reason)
        try:
            await temporalio.workflow.execute_activity(
                send_evaluation_disabled_email_activity,
                SendEvaluationDisabledEmailInputs(
                    team_id=evaluation["team_id"],
                    evaluation_id=evaluation["id"],
                    evaluation_name=evaluation.get("name", "Unknown evaluation"),
                    status_reason=email_status_reason,
                    human_readable_reason=spec.safe_message,
                    disabled_at=temporalio.workflow.now(),
                ),
                activity_id=f"send-eval-disabled-email-{evaluation['id']}-{email_status_reason}",
                schedule_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except Exception:
            logger.exception(
                "Failed to send evaluation disabled email",
                evaluation_id=evaluation["id"],
                team_id=evaluation["team_id"],
            )

    return build_skipped_workflow_result(
        evaluation=evaluation, evaluation_type=evaluation_type, skip_reason=skip_reason, message=result["reasoning"]
    )


def stopped_evaluation_error(evaluation: dict[str, Any]) -> NonReportableApplicationError:
    """The failure of a backfill run whose evaluation was disabled or deleted after the backfill started.

    The run fails instead of returning a skip. A backfill without rerun_existing starts its run under
    the live path's workflow id with ALLOW_DUPLICATE_FAILED_ONLY, so a completed skip would hold that
    id and a later backfill could not start the unit again once the evaluation is back on. The
    backfill reads the error type as its stop reason.
    """
    reason = "evaluation_deleted" if evaluation["deleted"] else "evaluation_disabled"
    return NonReportableApplicationError(
        f"Backfill run stopped: {reason}",
        {"evaluation_type": evaluation.get("evaluation_type", "llm_judge")},
        type=reason,
        non_retryable=True,
    )


def compact_backfill_result(result: WorkflowResult, backfill_id: str | None) -> WorkflowResult:
    # A backfill waits on its children, so each result lands in the backfill's own history. Hog
    # output has no size cap, and a page of large results can pass Temporal's history limit.
    if backfill_id is None:
        return result
    compact = result.copy()
    compact.pop("reasoning", None)
    compact.pop("message", None)
    return compact


@temporalio.workflow.defn(name="run-evaluation")
class RunEvaluationWorkflow(PostHogWorkflow):
    @staticmethod
    def parse_inputs(inputs: list[str]) -> RunEvaluationInputs:
        return RunEvaluationInputs(
            evaluation_id=inputs[0],
            event_data=json.loads(inputs[1]),
            backfill_id=inputs[2] if len(inputs) > 2 else None,
        )

    @temporalio.workflow.run
    async def run(self, inputs: RunEvaluationInputs) -> WorkflowResult:
        return compact_backfill_result(await self._run(inputs), inputs.backfill_id)

    async def _run(self, inputs: RunEvaluationInputs) -> WorkflowResult:
        # Every #71518-era run recorded the "remove-trial-evals" patch marker; accept those
        # histories for one release, then delete this call (temporal-workflow-versioning rule).
        temporalio.workflow.deprecate_patch("remove-trial-evals")

        start_time = temporalio.workflow.now()
        recover_backfill = inputs.backfill_id is not None and temporalio.workflow.patched(
            "evaluation-backfill-extended-retries"
        )

        # A backfill dispatcher ships only a reference, because capture accepts AI events several
        # times larger than a Temporal payload, which is capped near 2 MiB, so a large generation
        # cannot cross this boundary at all. Each activity that needs the body now reads it itself.
        event_data = inputs.event_data

        # One activity fetches the evaluation and, for hog and sentiment, also executes it and
        # emits its event, so three Temporal Cloud actions become one for these local evaluation
        # types, which are the large majority of volume.
        # Pre-patch histories replay the separate fetch/execute/emit commands below.
        result: EvaluationActivityResult | None = None
        emitted_in_activity = False
        if temporalio.workflow.patched("merge-local-eval-activities-2026-09"):
            try:
                outcome = await temporalio.workflow.execute_activity(
                    run_local_evaluation_activity,
                    RunLocalEvaluationInputs(
                        evaluation_id=inputs.evaluation_id,
                        event_data=event_data,
                        start_time=start_time,
                        backfill_id=inputs.backfill_id,
                    ),
                    start_to_close_timeout=HYDRATING_EMIT_START_TO_CLOSE_TIMEOUT,
                    # Total deadline including queue wait: without it a task stuck in the queue
                    # keeps the workflow RUNNING forever, and USE_EXISTING then blocks every later
                    # trigger for this (evaluation, event) pair.
                    schedule_to_close_timeout=backfill_timeout(
                        recover_backfill, HYDRATING_EMIT_SCHEDULE_TO_CLOSE_TIMEOUT
                    ),
                    # A hog or sentiment run is local and deterministic, so repeating it on the emit schedule is cheap.
                    retry_policy=backfill_retry_policy(recover_backfill, EMIT_EVENT_RETRY_POLICY),
                )
            except temporalio.exceptions.ActivityError as e:
                if isinstance(e.cause, ApplicationError) and e.cause.type == EMIT_EVALUATION_EVENT_FAILED_ERROR_TYPE:
                    # Feeds llma_eval_errors, the LLMAEvalsHighErrorRate numerator — once per
                    # workflow after retries end, matching the legacy emit path below.
                    increment_errors("emit_evaluation_event_failed")
                raise
            evaluation = outcome.evaluation
            result = outcome.result
            emitted_in_activity = outcome.emitted
        else:
            evaluation = await temporalio.workflow.execute_activity(
                fetch_evaluation_activity,
                inputs,
                schedule_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )

        evaluation_type = evaluation.get("evaluation_type", "llm_judge")

        # A backfill can outlive the evaluation it runs, so it checks before the billed judge call.
        # The run's outcome also tells the backfill to stop the rest of its page.
        if (
            result is None
            and inputs.backfill_id is not None
            and (evaluation["deleted"] or not evaluation["enabled"])
            and temporalio.workflow.patched("evaluation-backfill-skips-disabled-evaluation")
        ):
            if temporalio.workflow.patched("evaluation-backfill-stopped-run-fails-2026-11"):
                raise stopped_evaluation_error(evaluation)
            return build_skipped_workflow_result(
                evaluation=evaluation,
                evaluation_type=evaluation_type,
                skip_reason="evaluation_deleted" if evaluation["deleted"] else "evaluation_disabled",
            )

        if result is None:
            if evaluation_type == "hog":
                result = await temporalio.workflow.execute_activity(
                    execute_hog_eval_activity,
                    args=[evaluation, event_data],
                    schedule_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            elif evaluation_type == "sentiment":
                result = await temporalio.workflow.execute_activity(
                    execute_sentiment_eval_activity,
                    args=[evaluation, event_data],
                    schedule_to_close_timeout=timedelta(seconds=120),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            elif evaluation_type == "llm_judge":
                try:
                    result = await temporalio.workflow.execute_activity(
                        execute_llm_judge_activity,
                        ExecuteLLMJudgeInputs(
                            evaluation=evaluation,
                            event_data=event_data,
                            backfill_id=inputs.backfill_id if recover_backfill else None,
                        ),
                        # The waits for a live reference that is not in ai_events yet come on top of
                        # the time the judge call needs, so they do not cut into the provider timeout.
                        schedule_to_close_timeout=backfill_timeout(
                            recover_backfill, timedelta(minutes=6) + GENERATION_NOT_FOUND_RETRY_WINDOW
                        ),
                        retry_policy=backfill_retry_policy(recover_backfill, LLM_JUDGE_RETRY_POLICY),
                    )
                except temporalio.exceptions.ActivityError as e:
                    handled = await handle_llm_judge_activity_error(e, evaluation, evaluation_type)
                    if handled is not None:
                        return handled
                    raise
            else:
                raise ApplicationError(
                    f"Unsupported evaluation type: {evaluation_type}",
                    non_retryable=True,
                )

        if result is None:
            # Unreachable: every dispatch branch above assigns, returns, or raises. An assert
            # would wedge the workflow task in an infinite retry; this fails the run instead.
            raise ApplicationError(
                f"No evaluation result for type: {evaluation_type}",
                non_retryable=True,
            )

        # The generation left ai_events, so no $ai_evaluation event can describe it and the emit
        # activity would fail to read it. The backfill counts the run as skipped, not failed.
        # During a rolling deploy an old workflow worker can receive this result and schedule
        # the emit, so the patch keeps those histories replaying through the emit command.
        if result.get("skip_reason") == GENERATION_NOT_FOUND and temporalio.workflow.patched(
            "skip-emit-for-missing-generation-2026-10"
        ):
            return build_skipped_workflow_result(
                evaluation=evaluation,
                evaluation_type=evaluation_type,
                skip_reason=GENERATION_NOT_FOUND,
                message=result["reasoning"],
            )

        if is_terminal_user_error_result(result):
            return await handle_terminal_user_error_result(
                evaluation=evaluation,
                evaluation_type=evaluation_type,
                result=result,
            )

        if not emitted_in_activity:
            try:
                await temporalio.workflow.execute_activity(
                    emit_evaluation_event_activity,
                    EmitEvaluationEventInputs(
                        evaluation=evaluation,
                        event_data=event_data,
                        result=result,
                        start_time=start_time,
                        backfill_id=inputs.backfill_id,
                    ),
                    # The activity reads the generation itself when it was handed a reference, and
                    # that event can run to several MiB, so it gets the same budget as the local
                    # evaluation activity rather than the 30s a capture call alone would need.
                    start_to_close_timeout=HYDRATING_EMIT_START_TO_CLOSE_TIMEOUT,
                    schedule_to_close_timeout=HYDRATING_EMIT_SCHEDULE_TO_CLOSE_TIMEOUT,
                    retry_policy=EMIT_EVENT_RETRY_POLICY,
                )
            except Exception:
                increment_errors("emit_evaluation_event_failed", provider=result.get("provider"))
                raise

        if evaluation_type == "llm_judge" and not result.get("skipped"):
            try:
                await temporalio.workflow.execute_activity(
                    emit_internal_telemetry_activity,
                    EmitInternalTelemetryInputs(
                        evaluation=evaluation,
                        team_id=evaluation["team_id"],
                        result=result,
                    ),
                    schedule_to_close_timeout=timedelta(seconds=30),
                )
            except Exception:
                # Internal telemetry must not fail a workflow whose $ai_evaluation already
                # emitted: the workflow-level retry would re-emit it.
                logger.exception(
                    "Failed to emit internal telemetry",
                    evaluation_id=evaluation["id"],
                    team_id=evaluation["team_id"],
                )

        # Old histories must still issue their recorded activity or child-workflow command during replay.
        replay_legacy_eval_signal = not temporalio.workflow.patched("remove-per-evaluation-signal-2026-08")
        if (
            replay_legacy_eval_signal
            and evaluation_type == "llm_judge"
            and result.get("verdict") is True
            and result.get("reasoning")
        ):
            event_uuid = event_data.get("uuid", "")
            properties = event_data.get("properties", {})
            if isinstance(properties, str):
                properties = json.loads(properties)

            signal_inputs = EmitEvalSignalInputs(
                team_id=evaluation["team_id"],
                evaluation_id=evaluation["id"],
                evaluation_name=evaluation.get("name", "Unknown evaluation"),
                evaluation_prompt=(evaluation.get("evaluation_config") or {}).get("prompt", ""),
                event_uuid=event_uuid,
                event_type=event_data.get("event", ""),
                trace_id=properties.get("$ai_trace_id", ""),
                reasoning=result.get("reasoning", ""),
                model=result.get("model", ""),
                provider=result.get("provider", ""),
            )

            if temporalio.workflow.patched("emit-eval-signal-v2"):
                try:
                    await temporalio.workflow.start_child_workflow(
                        EmitEvalSignalWorkflow.run,
                        signal_inputs,
                        id=f"emit-eval-signal-{evaluation['team_id']}-{evaluation['id']}-{event_uuid}",
                        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                        parent_close_policy=temporalio.workflow.ParentClosePolicy.ABANDON,
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                        execution_timeout=timedelta(minutes=5),
                    )
                except Exception:
                    logger.exception(
                        "Failed to start eval signal workflow",
                        evaluation_id=evaluation["id"],
                        team_id=evaluation["team_id"],
                    )
            elif temporalio.workflow.patched("emit-eval-signal-v1"):
                try:
                    await temporalio.workflow.execute_activity(
                        emit_eval_signal_activity,
                        signal_inputs,
                        schedule_to_close_timeout=timedelta(seconds=120),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                except Exception:
                    logger.exception(
                        "Failed to emit eval signal",
                        evaluation_id=evaluation["id"],
                        team_id=evaluation["team_id"],
                    )
        workflow_result: WorkflowResult = {
            "reasoning": result["reasoning"],
            "evaluation_id": evaluation["id"],
            "evaluation_type": evaluation_type,
            "is_byok": result.get("is_byok", False),
            "skipped": result.get("skipped", False),
        }
        if "score" in result:
            workflow_result["score"] = result["score"]
        if "categories" in result:
            workflow_result["categories"] = result["categories"]
        if "verdict" in result:
            workflow_result["verdict"] = result["verdict"]
        if result.get("skipped"):
            skip_reason = result.get("skip_reason")
            if skip_reason is not None:
                workflow_result["skip_reason"] = skip_reason
        return workflow_result
