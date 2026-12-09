import uuid
import logging
from datetime import timedelta

import pytest

import temporalio.worker
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from posthog.temporal.warehouse_sources_queue_partition_management.types import (
    ManagePartitionsActivityInput,
    PartitionManagementInput,
)
from posthog.temporal.warehouse_sources_queue_partition_management.workflows import (
    RUN_ATTEMPTS,
    WarehouseSourcesQueuePartitionManagementWorkflow,
)

LOCK_ERROR = "Failed to create sourcebatch_20261114: canceling statement due to lock timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "attempt_errors",
    [
        [[]],
        [[LOCK_ERROR], []],
        [[LOCK_ERROR]] * (RUN_ATTEMPTS - 1) + [[]],
        [[LOCK_ERROR]] * RUN_ATTEMPTS,
    ],
    ids=["first_attempt_succeeds", "second_attempt_succeeds", "last_attempt_succeeds", "every_attempt_fails"],
)
async def test_workflow_retries_a_failed_run_later_and_alerts_only_on_the_last_attempt(
    attempt_errors: list[list[str]], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    alert_flags: list[bool] = []

    @activity.defn(name="manage_warehouse_sources_queue_partitions")
    async def fake_activity(inputs: ManagePartitionsActivityInput) -> dict:
        errors = attempt_errors[len(alert_flags)]
        alert_flags.append(inputs.alert_on_failure)
        return {
            "created": [],
            "already_existed": [],
            "dropped": [],
            "errors": errors,
            "alerts": [],
            "success": not errors,
        }

    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[WarehouseSourcesQueuePartitionManagementWorkflow],
            activities=[fake_activity],
            workflow_runner=temporalio.worker.UnsandboxedWorkflowRunner(),
        ):
            run = env.client.execute_workflow(
                WarehouseSourcesQueuePartitionManagementWorkflow.run,
                PartitionManagementInput(),
                id=str(uuid.uuid4()),
                task_queue=task_queue,
                execution_timeout=timedelta(days=1),
            )
            if attempt_errors[-1]:
                with pytest.raises(WorkflowFailureError) as exc_info:
                    await run
                cause = exc_info.value.cause
                assert isinstance(cause, ApplicationError) and not isinstance(cause, ActivityError)
                assert cause.non_retryable is True
                assert list(cause.details) == [[LOCK_ERROR]]
            else:
                assert (await run)["success"] is True

    assert len(alert_flags) == len(attempt_errors)
    assert alert_flags == [attempt == RUN_ATTEMPTS for attempt in range(1, len(attempt_errors) + 1)]
