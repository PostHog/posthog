"""Temporal wiring for data quality alerts on the shared alerts platform."""

import datetime as dt
from typing import TYPE_CHECKING

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

from posthog.temporal.common.base import PostHogWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

with workflow.unsafe.imports_passed_through():
    from posthog.temporal.common.utils import close_db_connections

    from products.alerts_platform.backend.facade.contracts import (
        RECORD_OUTCOMES_ACTIVITY,
        SourceBatchEvaluation,
        SourceEvaluationInputs,
        SourceOutcomeInputs,
    )
    from products.alerts_platform.backend.facade.payload import outcome_chunks
    from products.alerts_platform.backend.facade.temporal import start_deliveries

WORKFLOW_NAME = "data-quality-alert-evaluate"

EVALUATE_START_TO_CLOSE = dt.timedelta(seconds=20)
EVALUATE_SCHEDULE_TO_CLOSE = dt.timedelta(seconds=30)
RECORD_START_TO_CLOSE = dt.timedelta(seconds=8)
RECORD_SCHEDULE_TO_CLOSE = dt.timedelta(seconds=12)


@activity.defn
@close_db_connections
def evaluate_data_quality_alerts_activity(inputs: SourceEvaluationInputs) -> SourceBatchEvaluation:
    from products.data_quality.backend.alerts.evaluation import (  # noqa: PLC0415 - the workflow sandbox refuses a Django model import
        evaluate_data_quality_alert_batch,
    )

    return evaluate_data_quality_alert_batch(
        inputs.batch_key.team_id, inputs.batch_key.slot, dt.datetime.fromisoformat(inputs.cutoff)
    )


@workflow.defn(name=WORKFLOW_NAME)
class DataQualityAlertEvaluateWorkflow(PostHogWorkflow):
    """Evaluates one batch key, records what it decided, and starts the deliveries it asked for."""

    inputs_cls = SourceEvaluationInputs

    @workflow.run
    async def run(self, inputs: SourceEvaluationInputs) -> int:
        evaluation = await workflow.execute_activity(
            evaluate_data_quality_alerts_activity,
            inputs,
            start_to_close_timeout=EVALUATE_START_TO_CLOSE,
            schedule_to_close_timeout=EVALUATE_SCHEDULE_TO_CLOSE,
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        started = 0
        for chunk in outcome_chunks(evaluation.outcomes):
            await workflow.execute_activity(
                RECORD_OUTCOMES_ACTIVITY,
                SourceOutcomeInputs(team_id=inputs.batch_key.team_id, cutoff=inputs.cutoff, outcomes=chunk),
                start_to_close_timeout=RECORD_START_TO_CLOSE,
                schedule_to_close_timeout=RECORD_SCHEDULE_TO_CLOSE,
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            recorded = {str(outcome.configuration_id) for outcome in chunk}
            started += await start_deliveries(
                [delivery for delivery in evaluation.deliveries if delivery.configuration_id in recorded]
            )
        return started


ALERT_EVALUATION_WORKFLOWS: list[type[PostHogWorkflow]] = [DataQualityAlertEvaluateWorkflow]
ALERT_EVALUATION_ACTIVITIES: list["ActivityDefinition"] = [evaluate_data_quality_alerts_activity]
