from datetime import timedelta
from uuid import uuid4

import pytest
from unittest import TestCase

import temporalio.exceptions
from parameterized import parameterized
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.tasks.backend.temporal.process_task.activities.cleanup_sandbox import CompleteRunStreamInput
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (
    GetTaskProcessingContextInput,
    TaskProcessingContext,
)
from products.tasks.backend.temporal.process_task.activities.update_task_run_status import UpdateTaskRunStatusInput
from products.tasks.backend.temporal.process_task.workflow import (
    ProcessTaskInput,
    ProcessTaskWorkflow,
    _failure_error_type,
)


class TestFailureErrorType(TestCase):
    @parameterized.expand(
        [
            (
                "application_error_type",
                temporalio.exceptions.ApplicationError("boom", type="SandboxProvisionError"),
                "SandboxProvisionError",
            ),
            (
                "timeout_start_to_close",
                temporalio.exceptions.TimeoutError(
                    "timed out",
                    type=temporalio.exceptions.TimeoutType.START_TO_CLOSE,
                    last_heartbeat_details=[],
                ),
                "start_to_close",
            ),
            (
                "timeout_heartbeat",
                temporalio.exceptions.TimeoutError(
                    "timed out",
                    type=temporalio.exceptions.TimeoutType.HEARTBEAT,
                    last_heartbeat_details=[],
                ),
                "heartbeat",
            ),
            (
                "timeout_without_type",
                temporalio.exceptions.TimeoutError("timed out", type=None, last_heartbeat_details=[]),
                "RuntimeError",
            ),
            ("no_cause", None, "RuntimeError"),
            (
                "cause_without_type",
                temporalio.exceptions.CancelledError("cancelled"),
                "RuntimeError",
            ),
            (
                "application_error_empty_type",
                temporalio.exceptions.ApplicationError("boom", type=""),
                "RuntimeError",
            ),
        ]
    )
    def test_always_returns_a_string(self, _name: str, cause: BaseException | None, expected: str) -> None:
        result = _failure_error_type(cause, RuntimeError("outer"))
        assert result == expected
        assert isinstance(result, str)


@pytest.mark.asyncio
async def test_failed_activity_is_named_on_the_failed_status() -> None:
    statuses: list[UpdateTaskRunStatusInput] = []

    @activity.defn(name="get_task_processing_context")
    async def failing_context(input: GetTaskProcessingContextInput) -> TaskProcessingContext:
        raise temporalio.exceptions.ApplicationError(
            "database unavailable", type="OperationalError", non_retryable=True
        )

    @activity.defn(name="update_task_run_status")
    async def update_status(input: UpdateTaskRunStatusInput) -> None:
        statuses.append(input)

    @activity.defn(name="complete_run_stream")
    async def complete_stream(input: CompleteRunStreamInput) -> None:
        pass

    queue = f"failed-activity-test-{uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        async with Worker(
            environment.client,
            task_queue=queue,
            workflows=[ProcessTaskWorkflow],
            activities=[failing_context, update_status, complete_stream],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await environment.client.start_workflow(
                ProcessTaskWorkflow.run,
                ProcessTaskInput(run_id=str(uuid4())),
                id=queue,
                task_queue=queue,
                execution_timeout=timedelta(hours=1),
            )
            result = await handle.result()

    assert not result.success
    assert [(s.status, s.error_type, s.failed_activity_type, s.failed_activity_retry_state) for s in statuses] == [
        ("failed", "OperationalError", "get_task_processing_context", "NON_RETRYABLE_FAILURE")
    ]
