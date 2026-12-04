import json
import asyncio
import dataclasses
from datetime import timedelta

from temporalio import common, workflow
from temporalio.exceptions import ActivityError, ApplicationError

from posthog.temporal.common.base import PostHogWorkflow

from products.error_tracking.backend.logic.issue_tags.taggers.base import JevTagAnswers
from products.error_tracking.backend.temporal.fingerprint_embedding_result.types import (
    AutoMergeReopenedTarget,
    FingerprintEmbeddingMergeResult,
)
from products.error_tracking.backend.temporal.lifecycle.change_log import LifecycleChangeInputs, record_lifecycle_change
from products.error_tracking.backend.temporal.lifecycle.issue_created.types import (
    EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE,
    IssueCreatedSnapshot,
    IssueCreatedWorkflowInputs,
    IssueCreatedWorkflowResult,
    IssueEmbeddingPreparationResult,
    IssueSeverityInferenceResult,
)
from products.error_tracking.backend.temporal.lifecycle.issue_reopened.types import IssueReopenedWorkflowInputs
from products.error_tracking.backend.temporal.lifecycle.issue_reopened.workflow import run_issue_reopened_side_effects
from products.error_tracking.backend.temporal.lifecycle.policies import (
    ACTIVITY_RETRY_POLICY,
    ACTIVITY_START_TO_CLOSE_TIMEOUT,
    ALERT_DISPATCH_PATCH,
    ALERT_DISPATCH_RETRY_POLICY,
    ALERT_DISPATCH_SCHEDULE_TO_CLOSE_TIMEOUT,
)
from products.error_tracking.backend.temporal.lifecycle.summary_activity import execute_summary_activity

WORKFLOW_NAME = "error-tracking-issue-created"

SEVERITY_INFERENCE_PATCH = "error-tracking-severity-inference-activity"
SEVERITY_INFERENCE_RETRY_POLICY = common.RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
)
SEVERITY_INFERENCE_START_TO_CLOSE_TIMEOUT = timedelta(seconds=35)
# Alerts wait for inference, so a model outage must not hold them past this bound, retries included.
SEVERITY_INFERENCE_SCHEDULE_TO_CLOSE_TIMEOUT = timedelta(seconds=45)
ISSUE_TAGS_PATCH = "error-tracking-issue-tags-activity"
ISSUE_TAGS_RETRY_POLICY = common.RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
)
ISSUE_TAGS_START_TO_CLOSE_TIMEOUT = timedelta(seconds=35)
# Alerts do not wait for tags, so this bound only has to outlast a lifecycle queue backlog
# while the worker pool scales up.
ISSUE_TAGS_SCHEDULE_TO_CLOSE_TIMEOUT = timedelta(minutes=5)
MERGE_TARGET_TAGS_PATCH = "error-tracking-merge-target-tags-activity"
SUMMARY_ON_WRITE_PATCH = "error-tracking-summary-on-write-activity"
EMBEDDING_ACTIVITY_RETRY_POLICY = common.RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=15),
    maximum_attempts=4,
)


@workflow.defn(name=WORKFLOW_NAME)
class ErrorTrackingIssueCreatedWorkflow(PostHogWorkflow):
    @staticmethod
    def workflow_id_for(notification_id: str) -> str:
        return f"error-tracking-issue-created-{notification_id}"

    @staticmethod
    def parse_inputs(inputs: list[str]) -> IssueCreatedWorkflowInputs:
        if len(inputs) != 1:
            raise ValueError("Issue created workflow requires exactly one input")
        data = json.loads(inputs[0])
        # Event properties are loaded by reference inside activities to keep them out of Temporal payloads.
        data.pop("type", None)
        data.pop("event_properties", None)
        data["issue"] = IssueCreatedSnapshot(**data["issue"])
        return IssueCreatedWorkflowInputs(**data)

    @workflow.run
    async def run(self, inputs: IssueCreatedWorkflowInputs) -> IssueCreatedWorkflowResult:
        try:
            preparation = await workflow.execute_activity(
                "generate_issue_created_embedding_activity",
                inputs,
                result_type=IssueEmbeddingPreparationResult,
                start_to_close_timeout=ACTIVITY_START_TO_CLOSE_TIMEOUT,
                retry_policy=EMBEDDING_ACTIVITY_RETRY_POLICY,
            )
        except ActivityError as error:
            if not (
                isinstance(error.cause, ApplicationError)
                and error.cause.type == EMBEDDING_SERVICE_UNAVAILABLE_ERROR_TYPE
            ):
                raise
            workflow.logger.warning("Embedding service unavailable; emitting issue-created side effects without merge")
            (
                workflow.metric_meter()
                .with_additional_attributes({"reason": "embedding_service_unavailable"})
                .create_counter(
                    "error_tracking_issue_created_embedding_fail_open",
                    "Issue-created workflows that emitted side effects after embedding became unavailable",
                )
                .add(1)
            )
            preparation = IssueEmbeddingPreparationResult(
                team_exists=True,
                skipped_reason="embedding_service_unavailable",
            )
        if not preparation.team_exists:
            return IssueCreatedWorkflowResult()

        if preparation.embedding is not None:
            await workflow.execute_activity(
                "persist_issue_created_embedding_activity",
                preparation.embedding,
                start_to_close_timeout=ACTIVITY_START_TO_CLOSE_TIMEOUT,
                retry_policy=ACTIVITY_RETRY_POLICY,
            )
            merge_result = await workflow.execute_activity(
                "merge_issue_created_fingerprint_activity",
                preparation.embedding.merge_inputs,
                result_type=FingerprintEmbeddingMergeResult,
                start_to_close_timeout=ACTIVITY_START_TO_CLOSE_TIMEOUT,
                retry_policy=ACTIVITY_RETRY_POLICY,
            )
            if merge_result.merged_count > 0:
                tags = (
                    asyncio.create_task(
                        self._tag_issue(
                            "tag_issue_created_merge_target_activity",
                            inputs,
                            fail_open_counter="error_tracking_issue_created_merge_target_tags_fail_open",
                            description="Issue-created workflows whose merge target tag activity failed",
                        )
                    )
                    if workflow.patched(MERGE_TARGET_TAGS_PATCH)
                    else None
                )
                try:
                    # The exception belongs to the target issue now. A dormant target that the merge
                    # put back to active owes its subscribers a reopened notification; an already
                    # active target owes nothing, which matches a fingerprint that links directly.
                    if merge_result.reopened_target is None:
                        return IssueCreatedWorkflowResult(merged=True)
                    await run_issue_reopened_side_effects(_reopened_inputs(inputs, merge_result.reopened_target))
                    return IssueCreatedWorkflowResult(merged=True, notified=True)
                finally:
                    if tags is not None:
                        await tags

        # Runs before the alert and the side effects so that they carry the inferred severity.
        inputs, jev_tag_answers = await self._with_inferred_severity(inputs)

        # Only an issue that stayed on its own gets a created row: a merged one no longer exists.
        change_log = asyncio.create_task(
            record_lifecycle_change(
                LifecycleChangeInputs(
                    notification_id=inputs.notification_id,
                    team_id=inputs.team_id,
                    issue_id=inputs.issue_id,
                    kind="created",
                    event_uuid=inputs.event_uuid,
                    event_timestamp=inputs.event_timestamp,
                )
            )
        )

        # Patched: executions in flight when this activity shipped replay the old sequence.
        # Dispatch runs alongside the other side effects and is always awaited, so a
        # failure on either side never suppresses the other. Its open-ended retry covers
        # a Temporal outage; starts are idempotent on the notification id.
        dispatch = (
            asyncio.create_task(
                workflow.execute_activity(
                    "dispatch_issue_created_alert_activity",
                    inputs,
                    schedule_to_close_timeout=ALERT_DISPATCH_SCHEDULE_TO_CLOSE_TIMEOUT,
                    start_to_close_timeout=ACTIVITY_START_TO_CLOSE_TIMEOUT,
                    retry_policy=ALERT_DISPATCH_RETRY_POLICY,
                )
            )
            if workflow.patched(ALERT_DISPATCH_PATCH)
            else None
        )
        # Patched for the same reason. The alert and the emit activities do not wait for the summary.
        # The workflow awaits it before it completes, because a task left unawaited is dropped when the workflow returns.
        summary = (
            asyncio.create_task(
                execute_summary_activity(
                    "generate_issue_created_summary_activity",
                    inputs,
                    fail_open_counter="error_tracking_issue_created_summary_fail_open",
                    description="Issue-created workflows whose summary activity failed",
                )
            )
            if workflow.patched(SUMMARY_ON_WRITE_PATCH)
            else None
        )
        # Patched, and awaited like the summary: nothing on the alert path reads tags.
        tags = (
            asyncio.create_task(
                self._tag_issue(
                    "tag_issue_created_activity",
                    # Only this activity reads the answers, so only its input carries them.
                    dataclasses.replace(inputs, jev_tag_answers=jev_tag_answers),
                    fail_open_counter="error_tracking_issue_created_tags_fail_open",
                    description="Issue-created workflows whose tag activity failed",
                )
            )
            if workflow.patched(ISSUE_TAGS_PATCH)
            else None
        )
        try:
            await workflow.execute_activity(
                "emit_issue_created_internal_event_activity",
                inputs,
                start_to_close_timeout=ACTIVITY_START_TO_CLOSE_TIMEOUT,
                retry_policy=ACTIVITY_RETRY_POLICY,
            )
            await workflow.execute_activity(
                "emit_issue_created_signal_activity",
                inputs,
                start_to_close_timeout=ACTIVITY_START_TO_CLOSE_TIMEOUT,
                retry_policy=ACTIVITY_RETRY_POLICY,
            )
        finally:
            if dispatch is not None:
                await dispatch
            if summary is not None:
                await summary
            if tags is not None:
                await tags
            await change_log
        return IssueCreatedWorkflowResult(
            notified=True,
            embedding_skipped_reason=preparation.skipped_reason,
        )

    async def _with_inferred_severity(
        self, inputs: IssueCreatedWorkflowInputs
    ) -> tuple[IssueCreatedWorkflowInputs, JevTagAnswers | None]:
        """The inputs with the inferred severity, and the tag answers that the severity activity returned."""
        # The patch preserves deterministic replay for histories that do not contain this activity.
        if not inputs.severity_is_overridable() or not workflow.patched(SEVERITY_INFERENCE_PATCH):
            return inputs, None
        try:
            result = await workflow.execute_activity(
                "infer_issue_created_severity_activity",
                inputs,
                result_type=IssueSeverityInferenceResult,
                schedule_to_close_timeout=SEVERITY_INFERENCE_SCHEDULE_TO_CLOSE_TIMEOUT,
                start_to_close_timeout=SEVERITY_INFERENCE_START_TO_CLOSE_TIMEOUT,
                retry_policy=SEVERITY_INFERENCE_RETRY_POLICY,
            )
        except ActivityError:
            workflow.logger.warning("Severity inference failed; keeping the ingestion severity")
            (
                workflow.metric_meter()
                .create_counter(
                    "error_tracking_issue_created_severity_inference_fail_open",
                    "Issue-created workflows that kept the ingestion severity after inference failed",
                )
                .add(1)
            )
            return inputs, None
        if not result.resolved or result.stored_severity == inputs.issue.severity:
            return inputs, result.jev_tag_answers
        return (
            dataclasses.replace(inputs, issue=dataclasses.replace(inputs.issue, severity=result.stored_severity)),
            result.jev_tag_answers,
        )

    async def _tag_issue(
        self, activity: str, inputs: IssueCreatedWorkflowInputs, *, fail_open_counter: str, description: str
    ) -> None:
        try:
            await workflow.execute_activity(
                activity,
                inputs,
                schedule_to_close_timeout=ISSUE_TAGS_SCHEDULE_TO_CLOSE_TIMEOUT,
                start_to_close_timeout=ISSUE_TAGS_START_TO_CLOSE_TIMEOUT,
                retry_policy=ISSUE_TAGS_RETRY_POLICY,
            )
        except ActivityError:
            workflow.logger.warning("Issue tag activity %s failed; some tags may be missing", activity)
            workflow.metric_meter().create_counter(fail_open_counter, description).add(1)


def _reopened_inputs(
    inputs: IssueCreatedWorkflowInputs, target: AutoMergeReopenedTarget
) -> IssueReopenedWorkflowInputs:
    return IssueReopenedWorkflowInputs(
        notification_id=target.notification_id,
        team_id=inputs.team_id,
        issue_id=target.issue_id,
        issue=target.issue,
        # The new fingerprint and its exception: the merge moved both onto the target issue.
        fingerprint=inputs.fingerprint,
        event_uuid=inputs.event_uuid,
        event_timestamp=inputs.event_timestamp,
        assignee=target.assignee,
        previous_status=target.previous_status,
    )
