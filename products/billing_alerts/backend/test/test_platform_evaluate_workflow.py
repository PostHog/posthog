import uuid

import pytest

from django.conf import settings

from temporalio import activity
from temporalio.api.enums.v1 import EventType
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.alerts_platform.backend.facade.contracts import (
    RECORD_OUTCOMES_ACTIVITY,
    AlertBatchKey,
    AlertDeliveryRequest,
    AlertEventKind,
    PlatformAlertOutcome,
    SourceBatchEvaluation,
    SourceEvaluationInputs,
    SourceKind,
    SourceOutcomeInputs,
)
from products.billing_alerts.backend.temporal.platform_evaluate import BillingAlertPlatformEvaluateWorkflow

CONFIGURATION_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
EVALUATION_KEY = "slot:2026-06-23T11:59"


def _fired() -> SourceBatchEvaluation:
    outcome = PlatformAlertOutcome.ungrouped(
        configuration_id=CONFIGURATION_ID,
        evaluation_key=EVALUATION_KEY,
        consecutive_failures=0,
        kind=AlertEventKind.FIRING,
        new_state="firing",
        notified=True,
        failed=False,
        value=150.0,
    )
    delivery = AlertDeliveryRequest(
        source=SourceKind.BILLING,
        team_id=1,
        configuration_id=str(CONFIGURATION_ID),
        evaluation_key=EVALUATION_KEY,
        destination_alert_id=str(CONFIGURATION_ID),
        event_ids_by_kind={"firing": "$billing_alert_firing"},
        owned_by_platform=True,
    )
    return SourceBatchEvaluation(outcomes=(outcome,), deliveries=(delivery,))


@pytest.mark.asyncio
async def test_a_firing_check_starts_its_delivery_after_the_record() -> None:
    recorded: list[SourceOutcomeInputs] = []

    @activity.defn(name="evaluate_billing_alerts_activity")
    async def evaluate(_: SourceEvaluationInputs) -> SourceBatchEvaluation:
        return _fired()

    @activity.defn(name=RECORD_OUTCOMES_ACTIVITY)
    async def record(inputs: SourceOutcomeInputs) -> int:
        recorded.append(inputs)
        return len(inputs.outcomes)

    inputs = SourceEvaluationInputs(
        source=SourceKind.BILLING,
        cutoff="2026-06-23T12:00:00+00:00",
        batch_key=AlertBatchKey(team_id=1, slot="2026-06-23T11:59"),
    )
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        async with Worker(
            environment.client,
            task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
            workflows=[BillingAlertPlatformEvaluateWorkflow],
            activities=[evaluate, record],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await environment.client.start_workflow(
                BillingAlertPlatformEvaluateWorkflow.run,
                inputs,
                id=str(uuid.uuid4()),
                task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
            )
            started = await handle.result()
            history = await handle.fetch_history()

    children = [
        event.child_workflow_execution_started_event_attributes
        for event in history.events
        if event.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED
    ]
    assert (started, len(recorded), [child.workflow_type.name for child in children]) == (
        1,
        1,
        ["alerts-platform-deliver-preview"],
    )
