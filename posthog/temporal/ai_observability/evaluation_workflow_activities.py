import os
import json
import uuid
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from django.conf import settings
from django.db import transaction

import structlog
import temporalio
from structlog.contextvars import bind_contextvars
from temporalio.exceptions import ApplicationError

from posthog.api.capture import CaptureInternalError
from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.ph_client import SYNC_SEND_MAX_RETRIES, SYNC_SEND_TIMEOUT_SECONDS
from posthog.sync import database_sync_to_async, database_sync_to_async_pool
from posthog.temporal.ai_observability.evaluation_errors import is_terminal_user_error_result
from posthog.temporal.ai_observability.evaluation_event_io import (
    GenerationNotFoundError,
    as_utc_datetime,
    hydrate_event_reference,
)
from posthog.temporal.ai_observability.evaluation_hog import run_hog_eval_for_event
from posthog.temporal.ai_observability.evaluation_llm_judge import DEFAULT_JUDGE_MODEL
from posthog.temporal.ai_observability.evaluation_sentiment import run_sentiment_eval
from posthog.temporal.ai_observability.evaluation_types import (
    EvaluationActivityResult,
    build_generation_not_found_result,
)
from posthog.temporal.ai_observability.metrics import increment_emit_event_outcome
from posthog.temporal.ai_observability.retries import is_last_attempt
from posthog.temporal.ai_observability.team_capture import capture_ai_internal_for_team, raise_emit_failure
from posthog.temporal.common.errors import NonReportableApplicationError

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.ai_observability.backend.models.evaluations import Evaluation, EvaluationStatus
from products.ai_observability.backend.models.provider_keys import LLMProviderKey

logger = structlog.get_logger(__name__)

SOURCE_AI_PROPERTIES_TO_COPY = ("$ai_prompt_name", "$ai_prompt_version")

EMIT_EVALUATION_EVENT_FAILED_ERROR_TYPE = "EmitEvaluationEventFailed"


def backfill_verdict_timestamp(
    unit_timestamp: datetime, evaluation_id: str, backfill_id: str, unit_id: str
) -> datetime:
    """Spread a backfilled verdict inside the second its unit sits in.

    The Kafka deduplicator keys a row on (timestamp, distinct_id, team_id, event), so backfilled
    `$ai_evaluation` events that share a timestamp collide and all but one are dropped. Hashing all
    three ids keeps the offset stable across activity retries, so a retried emit still collapses
    into the original. Ingestion keeps millisecond precision, so the spread is about 1000 buckets.
    """
    digest = hashlib.sha256(f"{evaluation_id}:{backfill_id}:{unit_id}".encode()).digest()
    return unit_timestamp + timedelta(microseconds=int.from_bytes(digest[:8], "big") % 1_000_000)


@frozen
class RunEvaluationInputs:
    evaluation_id: str
    event_data: dict[str, Any]
    backfill_id: str | None = None

    @property
    def properties_to_log(self) -> dict[str, Any]:
        return {
            "evaluation_id": self.evaluation_id,
            "team_id": self.event_data.get("team_id"),
        }


def fetch_evaluation(evaluation_id: str, team_id: int) -> dict[str, Any]:
    """Fetch evaluation config from Postgres."""
    try:
        evaluation = Evaluation.objects.select_related(
            "model_configuration",
            "model_configuration__provider_key",
        ).get(id=evaluation_id, team_id=team_id)

        model_configuration = None
        if evaluation.model_configuration:
            mc = evaluation.model_configuration
            model_configuration = {
                "provider": mc.provider,
                "model": mc.model,
                "provider_key_id": str(mc.provider_key_id) if mc.provider_key_id else None,
            }

        return {
            "id": str(evaluation.id),
            "name": evaluation.name,
            "evaluation_type": evaluation.evaluation_type,
            "evaluation_config": evaluation.evaluation_config,
            "output_type": evaluation.output_type,
            "output_config": evaluation.output_config,
            "team_id": evaluation.team_id,
            "model_configuration": model_configuration,
            "enabled": evaluation.enabled,
            "deleted": evaluation.deleted,
        }
    except Evaluation.DoesNotExist:
        logger.exception("Evaluation not found", evaluation_id=evaluation_id)
        raise ValueError(f"Evaluation {evaluation_id} not found")


@temporalio.activity.defn
async def fetch_evaluation_activity(inputs: RunEvaluationInputs) -> dict[str, Any]:
    """Fetch evaluation config from Postgres."""
    bind_contextvars(team_id=inputs.event_data.get("team_id"), evaluation_id=inputs.evaluation_id)
    return await database_sync_to_async(fetch_evaluation)(inputs.evaluation_id, inputs.event_data["team_id"])


@temporalio.activity.defn
async def update_key_state_activity(key_id: str, state: str, error_message: str | None) -> None:
    """Update the state of an LLM provider key."""

    def _update() -> None:
        try:
            key = LLMProviderKey.objects.get(id=key_id)
            key.state = state
            key.error_message = error_message
            key.save(update_fields=["state", "error_message"])
        except LLMProviderKey.DoesNotExist:
            logger.warning("Tried to update state for non-existent key", key_id=key_id)

    await database_sync_to_async(_update)()


@temporalio.activity.defn
async def disable_evaluation_activity(
    evaluation_id: str, team_id: int, status_reason: str = "", status_reason_detail: str | None = None
) -> bool:
    """Transition an evaluation into the ERROR state when the workflow hits a terminal skippable error.

    Returns True only for the first workflow that disables a running evaluation. Later in-flight
    workflows can hit the same terminal error after the first transition, but shouldn't send
    duplicate disabled notifications or write duplicate activity log rows. An evaluation that was
    already off keeps its new error state, but returns False, because nothing was disabled.
    """

    def _disable() -> bool:
        reason = status_reason or "provider_key_required"
        with transaction.atomic():
            evaluation = Evaluation.objects.select_for_update().filter(id=evaluation_id, team_id=team_id).first()
            if evaluation is None:
                return False

            if evaluation.status == EvaluationStatus.ERROR and not evaluation.enabled:
                return False

            was_enabled = evaluation.enabled
            evaluation.set_status("error", reason, status_reason_detail)

        if was_enabled:
            capture_evaluation_auto_disabled(evaluation, trigger="run_error")
        return was_enabled

    return await database_sync_to_async(_disable)()


@dataclass
class SendEvaluationDisabledEmailInputs:
    team_id: int
    evaluation_id: str
    evaluation_name: str
    status_reason: str
    human_readable_reason: str
    disabled_at: datetime | None = None


_STATUS_REASON_SUBJECTS = {
    "provider_key_required": "Your AI observability evaluation was disabled because it has no provider API key",
    "no_default_model": "Your AI observability evaluation was disabled because no default model is configured",
    "provider_key_deleted": "Your AI observability evaluation was disabled because its provider API key was removed",
    "provider_key_invalid": "Your AI observability evaluation was disabled because its provider API key is invalid",
    "provider_key_permission_denied": "Your AI observability evaluation was disabled because its provider API key lacks model access",
    "provider_key_quota_exceeded": "Your AI observability evaluation was disabled because its provider API key quota was exceeded",
    "provider_key_rate_limited": "Your AI observability evaluation was disabled because its provider API key is being rate limited",
    "model_not_found": "Your AI observability evaluation was disabled because its model was not found",
    "model_not_supported": "Your AI observability evaluation was disabled because its model does not support chat completions",
    "hog_error": "Your AI observability evaluation was disabled because its Hog code failed",
}


@temporalio.activity.defn
async def send_evaluation_disabled_email_activity(inputs: SendEvaluationDisabledEmailInputs) -> None:
    """Email subscribed org members who can view the evaluation when it enters the ERROR state."""

    def _send() -> None:
        from posthog.email import EmailMessage, is_email_available
        from posthog.tasks.email import NotificationSetting, get_members_to_notify

        if not is_email_available(with_absolute_urls=True):
            logger.info(
                "Email not available, skipping evaluation disabled notification",
                team_id=inputs.team_id,
                evaluation_id=inputs.evaluation_id,
            )
            return

        try:
            team = Team.objects.select_related("organization").get(id=inputs.team_id)
        except Team.DoesNotExist:
            logger.warning("Team not found for evaluation disabled email", team_id=inputs.team_id)
            return

        evaluation = Evaluation.objects.filter(id=inputs.evaluation_id, team_id=team.id, deleted=False).first()
        if evaluation is None:
            logger.info(
                "Evaluation not found for evaluation disabled email",
                team_id=inputs.team_id,
                evaluation_id=inputs.evaluation_id,
            )
            return

        settings_url = f"/project/{team.pk}/settings/project-ai-observability#ai-observability-byok"
        evaluation_url = f"/project/{team.pk}/ai-evals/evaluations/{inputs.evaluation_id}"
        campaign_key = f"llm_analytics_eval_disabled_{inputs.evaluation_id}_{inputs.status_reason}"
        if inputs.disabled_at is not None:
            campaign_key = f"{campaign_key}_{int(inputs.disabled_at.timestamp() * 1_000_000)}"
        subject = _STATUS_REASON_SUBJECTS.get(
            inputs.status_reason, f'Your evaluation "{inputs.evaluation_name}" has been disabled'
        )

        message = EmailMessage(
            campaign_key=campaign_key,
            subject=subject,
            template_name="ai_observability_evaluation_disabled",
            template_context={
                "evaluation_name": inputs.evaluation_name,
                "disabled_reason": inputs.human_readable_reason,
                "settings_url": settings_url,
                "evaluation_url": evaluation_url,
            },
        )

        for membership in get_members_to_notify(team, NotificationSetting.AI_EVALUATION_DISABLED.value):
            if UserAccessControl(membership.user, team).check_access_level_for_object(evaluation, "viewer"):
                message.add_user_recipient(membership.user)

        if message.to:
            message.send()
            logger.info(
                "Sent evaluation disabled email",
                team_id=inputs.team_id,
                evaluation_id=inputs.evaluation_id,
                status_reason=inputs.status_reason,
                recipient_count=len(message.to),
            )

        try:
            _capture_organization_event(
                team.id,
                "llma evaluation disabled email sent",
                {
                    "evaluation_id": inputs.evaluation_id,
                    "team_id": team.id,
                    "status_reason": inputs.status_reason,
                    "recipient_count": len(message.to),
                },
            )
        except Exception:
            # A raise here would retry the activity and send the email twice.
            logger.warning("evaluation_disabled_email_capture_failed", team_id=team.id, exc_info=True)

    await database_sync_to_async(_send)()


@frozen
class EmitEvaluationEventInputs:
    evaluation: dict[str, Any]
    event_data: dict[str, Any]
    result: EvaluationActivityResult
    start_time: datetime
    backfill_id: str | None = None

    @property
    def properties_to_log(self) -> dict[str, Any]:
        return {
            "team_id": self.event_data.get("team_id"),
            "evaluation_id": self.evaluation.get("id"),
        }


def build_evaluation_event_properties(
    evaluation: dict[str, Any],
    result: EvaluationActivityResult,
    start_time: datetime,
    backfill_id: str | None = None,
) -> dict[str, Any]:
    """Assemble the target-independent `$ai_evaluation` properties shared by all emit paths.

    Callers add the target linkage on top ($ai_target_id / $ai_target_type and friends) —
    generation evals point at the source event UUID, trace evals at the trace id.
    """
    allows_na = result.get("allows_na", False)
    evaluation_type = evaluation.get("evaluation_type", "llm_judge")

    properties: dict[str, Any] = {
        "$ai_evaluation_id": evaluation["id"],
        "$ai_evaluation_name": evaluation["name"],
        "$ai_evaluation_type": "online",
        "$ai_evaluation_runtime": evaluation_type,
        "$ai_evaluation_result_type": result["result_type"],
        "$ai_evaluation_start_time": start_time.isoformat(),
        "$ai_evaluation_reasoning": result["reasoning"],
        "$ai_evaluation_trigger": "backfill" if backfill_id else "live",
    }

    if backfill_id:
        properties["$ai_evaluation_backfill_id"] = backfill_id

    if result.get("skipped"):
        properties["$ai_evaluation_skipped"] = True
        properties["$ai_evaluation_skip_reason"] = result.get("skip_reason")

    if result.get("input_truncated"):
        properties["$ai_evaluation_input_truncated"] = True

    # Keyed on a model rather than on the skip flag: a skip that reached the provider was billed,
    # and a skip that never called one carries no model, so it still gets no attribution.
    if evaluation_type == "llm_judge" and result.get("model"):
        properties["$ai_model"] = result.get("model", DEFAULT_JUDGE_MODEL)
        properties["$ai_provider"] = result.get("provider", "openai")
        properties["$ai_input_tokens"] = result.get("input_tokens", 0)
        properties["$ai_output_tokens"] = result.get("output_tokens", 0)
        properties["$ai_evaluation_model"] = result.get("model", DEFAULT_JUDGE_MODEL)
        properties["$ai_evaluation_provider"] = result.get("provider", "openai")
        properties["$ai_evaluation_key_type"] = "byok" if result.get("is_byok") else "posthog"
        properties["$ai_evaluation_key_id"] = result.get("key_id")
        if "judge_method" in result and not result.get("skipped"):
            properties["$ai_evaluation_judge_method"] = result["judge_method"]
        if "probability" in result:
            properties["$ai_evaluation_probability"] = result["probability"]

    if result["result_type"] == "categorical":
        properties["$ai_evaluation_allows_na"] = allows_na
        # Native JSON property reads turn [] into NULL, so applicability preserves empty results.
        properties["$ai_evaluation_applicable"] = result.get("applicable", not result.get("skipped", False))
        if not result.get("skipped") and result.get("applicable", True) and "categories" in result:
            properties["$ai_evaluation_categorical_result"] = result["categories"]
    elif result["result_type"] == "numeric":
        properties["$ai_evaluation_allows_na"] = allows_na
        if allows_na:
            properties["$ai_evaluation_applicable"] = result.get("applicable", not result.get("skipped", False))
        if not result.get("skipped") and result.get("applicable", True):
            if "score" in result:
                properties["$ai_evaluation_numeric_result"] = result["score"]
            if "score_min" in result:
                properties["$ai_evaluation_numeric_result_min"] = result["score_min"]
            if "score_max" in result:
                properties["$ai_evaluation_numeric_result_max"] = result["score_max"]
    elif result["result_type"] == "sentiment":
        if not result.get("skipped"):
            properties["$ai_sentiment_label"] = result.get("sentiment_label")
            properties["$ai_sentiment_score"] = result.get("sentiment_score")
            properties["$ai_sentiment_scores"] = result.get("sentiment_scores")
            properties["$ai_sentiment_messages"] = result.get("sentiment_messages")
            properties["$ai_sentiment_message_count"] = result.get("sentiment_message_count")
    else:
        properties["$ai_evaluation_allows_na"] = allows_na
        if allows_na:
            applicable = result.get("applicable", True)
            properties["$ai_evaluation_applicable"] = applicable
            if applicable:
                properties["$ai_evaluation_result"] = result["verdict"]
        else:
            properties["$ai_evaluation_result"] = result["verdict"]

    return properties


def _evaluation_event_uuid() -> str | None:
    """One workflow emits one $ai_evaluation, so its uuid derives from the workflow id, which
    survives activity retries and workflow-level retries alike. A manual re-run mints a new
    workflow id (it embeds a ms timestamp), so re-runs still get distinct events."""
    if not temporalio.activity.in_activity():
        return None
    workflow_id = temporalio.activity.info().workflow_id
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"posthog://ai-evaluation/{workflow_id}"))


def capture_evaluation_run_usage(
    evaluation: Mapping[str, object],
    result: EvaluationActivityResult,
    *,
    team_id: int,
) -> None:
    properties: dict[str, object] = {
        "evaluation_id": str(evaluation["id"]),
        "team_id": team_id,
        "result_type": result["result_type"],
        "status": "skipped" if result.get("skipped") else "completed",
    }
    if evaluation.get("evaluation_type", "llm_judge") == "llm_judge" and result.get("model"):
        properties.update(
            {
                key: value
                for key, value in result.items()
                if key in ("model", "provider", "input_tokens", "output_tokens", "total_tokens")
            }
        )
    if "verdict" in result and not result.get("skipped"):
        properties["verdict"] = result["verdict"]
    _capture_organization_event(team_id, "llm analytics evaluation executed", properties)


def capture_evaluation_auto_disabled(evaluation: Evaluation, *, trigger: Literal["run_error", "key_deleted"]) -> None:
    """Record that PostHog turned a running evaluation off. Never raises, so callers can't lose the transition."""
    try:
        properties: dict[str, object] = {
            "evaluation_id": str(evaluation.id),
            "team_id": evaluation.team_id,
            "evaluation_type": evaluation.evaluation_type,
            "target": evaluation.target,
            "status_reason": str(evaluation.status_reason),
            "trigger": trigger,
        }
        model_configuration = evaluation.model_configuration
        if evaluation.evaluation_type == "llm_judge" and model_configuration is not None:
            properties["provider"] = model_configuration.provider
            properties["model"] = model_configuration.model
        _capture_organization_event(evaluation.team_id, "llma evaluation auto disabled", properties)
    except Exception:
        logger.warning("evaluation_auto_disabled_capture_failed", team_id=evaluation.team_id, exc_info=True)


def _capture_organization_event(team_id: int, event: str, properties: dict[str, object]) -> None:
    from posthog.tasks.usage_report import get_ph_client  # noqa: PLC0415 - keeps billing imports off worker startup

    organization_id = str(Team.objects.filter(id=team_id).values_list("organization_id", flat=True).get())
    ph_client = get_ph_client(
        sync_mode=True,
        max_retries=SYNC_SEND_MAX_RETRIES,
        timeout=SYNC_SEND_TIMEOUT_SECONDS,
        disabled=bool(settings.TEST or os.environ.get("OPT_OUT_CAPTURE", False)),
    )
    ph_client.capture(
        distinct_id=f"org-{organization_id}",
        event=event,
        properties=properties,
        groups={"organization": organization_id, "instance": settings.SITE_URL},
    )
    ph_client.flush()


async def emit_generation_evaluation_event(inputs: EmitEvaluationEventInputs) -> None:
    """Emit the $ai_evaluation event via capture_internal so it routes through the ingestion
    pipeline for cost calculation. A billing-limited capture drops the event without failing
    the caller. The event timestamp never comes from emit time: ingestion dedup keys on
    (timestamp, event, distinct_id, token), so only a stable timestamp lets a retried emit
    collapse into the original."""
    evaluation = inputs.evaluation
    # The judge path reads the same generation twice, once here and once in the judge activity.
    # Both are point lookups on the ai_events sort key, which is cheaper than pushing an event
    # that capture accepts at several times the size of a Temporal payload, which is capped near 2 MiB.
    event_data = await database_sync_to_async(hydrate_event_reference, thread_sensitive=False)(inputs.event_data)
    result = inputs.result
    start_time = inputs.start_time

    def _emit() -> None:
        source_props = (
            json.loads(event_data["properties"])
            if isinstance(event_data["properties"], str)
            else event_data["properties"]
        )

        properties = build_evaluation_event_properties(evaluation, result, start_time, inputs.backfill_id)
        properties.update(
            {
                "$ai_target_event_id": event_data["uuid"],
                "$ai_target_event_type": event_data["event"],
                "$ai_target_id": event_data["uuid"],
                "$ai_target_type": "generation_uuid",
                "$ai_trace_id": source_props.get("$ai_trace_id"),
                "$session_id": source_props.get("$session_id"),
            }
        )

        for property_name in SOURCE_AI_PROPERTIES_TO_COPY:
            if source_props.get(property_name) is not None:
                properties[property_name] = source_props[property_name]

        capture_ai_internal_for_team(
            team_id=event_data["team_id"],
            event_name="$ai_evaluation",
            event_source="llm_analytics_evaluation",
            distinct_id=event_data["distinct_id"],
            # A backfilled verdict sits at its generation's time so time-bucketed views line it
            # up with the trace it grades instead of with the day the backfill ran.
            timestamp=(
                backfill_verdict_timestamp(
                    as_utc_datetime(event_data["timestamp"]),
                    str(evaluation["id"]),
                    inputs.backfill_id,
                    str(event_data["uuid"]),
                )
                if inputs.backfill_id
                else start_time
            ),
            properties=properties,
            event_uuid=_evaluation_event_uuid(),
        )
        # Completed LLM judge runs emit telemetry in the workflow's separate activity.
        if evaluation.get("evaluation_type", "llm_judge") != "llm_judge" or result.get("skipped"):
            try:
                capture_evaluation_run_usage(evaluation, result, team_id=event_data["team_id"])
            except Exception:
                # Telemetry failures must not retry an already emitted evaluation.
                logger.warning("evaluation_usage_capture_failed", team_id=event_data["team_id"], exc_info=True)

    try:
        await database_sync_to_async(_emit, thread_sensitive=False)()
        increment_emit_event_outcome("success")
    except CaptureInternalError as e:
        if e.is_billing_limit_exceeded:
            increment_emit_event_outcome("dropped_billing_limited")
            logger.info("Skipping eval event emission; team over billing quota", team_id=event_data["team_id"])
            return
        increment_emit_event_outcome("failed")
        raise_emit_failure(e)
    except Exception as e:
        increment_emit_event_outcome("failed")
        raise_emit_failure(e)


@temporalio.activity.defn
async def emit_evaluation_event_activity(inputs: EmitEvaluationEventInputs) -> None:
    """Emit $ai_evaluation event via capture_internal so it routes through the ingestion pipeline for cost calculation."""
    await emit_generation_evaluation_event(inputs)


@dataclass
class EmitInternalTelemetryInputs:
    evaluation: dict[str, Any]
    team_id: int
    result: EvaluationActivityResult

    @property
    def properties_to_log(self) -> dict[str, Any]:
        return {
            "team_id": self.team_id,
            "evaluation_id": self.evaluation.get("id"),
        }


@temporalio.activity.defn
async def emit_internal_telemetry_activity(inputs: EmitInternalTelemetryInputs) -> None:
    """Emit telemetry event to PostHog org for internal tracking."""
    await database_sync_to_async(capture_evaluation_run_usage, thread_sensitive=False)(
        inputs.evaluation,
        inputs.result,
        team_id=inputs.team_id,
    )


@frozen
class RunLocalEvaluationInputs:
    evaluation_id: str
    event_data: dict[str, Any]
    start_time: datetime
    backfill_id: str | None = None

    @property
    def properties_to_log(self) -> dict[str, Any]:
        return {
            "evaluation_id": self.evaluation_id,
            "team_id": self.event_data.get("team_id"),
        }


@frozen
class LocalEvaluationOutcome:
    """What `run_local_evaluation_activity` handled.

    `result` is None when the evaluation runs on an LLM judge: the activity only fetched the
    config, and the workflow must run the judge with its own timeout and retry policy. `emitted`
    says whether the $ai_evaluation event was sent here, so the workflow never emits a second one.
    """

    evaluation: dict[str, Any]
    result: EvaluationActivityResult | None
    emitted: bool


@temporalio.activity.defn
async def run_local_evaluation_activity(inputs: RunLocalEvaluationInputs) -> LocalEvaluationOutcome:
    """Fetch the evaluation and, for hog and sentiment, execute it and emit its event in one
    activity. These runtimes make no external call, so one activity replaces three Temporal
    Cloud actions. llm_judge returns after the fetch: the judge needs its own activity and
    retry policy. Terminal user errors skip the emit; the workflow owns disable and notify.
    """
    bind_contextvars(team_id=inputs.event_data.get("team_id"), evaluation_id=inputs.evaluation_id)
    evaluation = await database_sync_to_async_pool(fetch_evaluation)(inputs.evaluation_id, inputs.event_data["team_id"])

    evaluation_type = evaluation.get("evaluation_type", "llm_judge")
    stale_backfill = inputs.backfill_id is not None and (evaluation["deleted"] or not evaluation["enabled"])
    if evaluation_type not in ("hog", "sentiment") or stale_backfill:
        # An llm_judge returns before the read: its own activity hydrates what it grades. A backfill
        # of an evaluation turned off since it started returns unrun, so the workflow reports the skip.
        return LocalEvaluationOutcome(evaluation=evaluation, result=None, emitted=False)

    try:
        event_data = await database_sync_to_async(hydrate_event_reference, thread_sensitive=False)(inputs.event_data)
    except GenerationNotFoundError:
        return LocalEvaluationOutcome(
            evaluation=evaluation, result=build_generation_not_found_result(evaluation), emitted=False
        )
    if evaluation_type == "hog":
        result = await run_hog_eval_for_event(evaluation, event_data)
    else:
        result = await run_sentiment_eval(evaluation, event_data)

    emitted = False
    if not is_terminal_user_error_result(result):
        try:
            await emit_generation_evaluation_event(
                EmitEvaluationEventInputs(
                    evaluation=evaluation,
                    event_data=event_data,
                    result=result,
                    start_time=inputs.start_time,
                    backfill_id=inputs.backfill_id,
                )
            )
        except Exception as error:
            # Typed so the workflow counts one emit failure per run, after retries end.
            error_class = ApplicationError if is_last_attempt() else NonReportableApplicationError
            raise error_class("Failed to emit $ai_evaluation", type=EMIT_EVALUATION_EVENT_FAILED_ERROR_TYPE) from error
        emitted = True
    return LocalEvaluationOutcome(evaluation=evaluation, result=result, emitted=emitted)
