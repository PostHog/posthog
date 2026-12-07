from collections.abc import Sequence
from datetime import timedelta
from uuid import uuid4

import pytest
from unittest import TestCase

import temporalio.exceptions
from parameterized import parameterized
from temporalio import activity
from temporalio.common import RawValue
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (
    GetTaskProcessingContextInput,
    TaskProcessingContext,
)
from products.tasks.backend.temporal.process_task.activities.send_followup_to_sandbox import SendFollowupToSandboxInput
from products.tasks.backend.temporal.process_task.activities.update_task_run_status import UpdateTaskRunStatusInput
from products.tasks.backend.temporal.process_task.workflow import (
    ProcessTaskInput,
    ProcessTaskWorkflow,
    ResumedSandboxState,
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


def _context(input: GetTaskProcessingContextInput) -> TaskProcessingContext:
    return TaskProcessingContext(
        task_id=str(uuid4()),
        run_id=input.run_id,
        team_id=1,
        team_uuid=str(uuid4()),
        organization_id=str(uuid4()),
        github_integration_id=None,
        repository=None,
        distinct_id="failed-activity-test",
        environment="cloud",
        create_pr=False,
        use_modal_resume_snapshots=False,
        sandbox_event_ingest_enabled=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_activity", ["get_task_processing_context", "send_followup_to_sandbox"])
async def test_failed_activity_is_named_on_the_failed_status(failing_activity: str) -> None:
    statuses: list[UpdateTaskRunStatusInput] = []

    def fail() -> None:
        raise temporalio.exceptions.ApplicationError(
            "database unavailable", type="OperationalError", non_retryable=True
        )

    @activity.defn(name="get_task_processing_context")
    async def context(input: GetTaskProcessingContextInput) -> TaskProcessingContext:
        if failing_activity == "get_task_processing_context":
            fail()
        return _context(input)

    @activity.defn(name="send_followup_to_sandbox")
    async def send_followup(input: SendFollowupToSandboxInput) -> str | None:
        fail()
        return None

    @activity.defn(name="update_task_run_status")
    async def update_status(input: UpdateTaskRunStatusInput) -> None:
        statuses.append(input)

    @activity.defn(dynamic=True)
    async def plumbing(args: Sequence[RawValue]) -> None:
        return None

    queue = f"failed-activity-test-{uuid4()}"
    async with await WorkflowEnvironment.start_time_skipping() as environment:
        async with Worker(
            environment.client,
            task_queue=queue,
            workflows=[ProcessTaskWorkflow],
            activities=[context, send_followup, update_status, plumbing],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await environment.client.start_workflow(
                ProcessTaskWorkflow.run,
                ProcessTaskInput(
                    run_id=str(uuid4()),
                    create_pr=False,
                    resumed_sandbox=ResumedSandboxState(
                        sandbox_id="sb-failed-activity-test",
                        sandbox_url="https://sandbox.example.com",
                        connect_token=None,
                        ci_repetitions=0,
                        pr_fingerprint=None,
                        pr_progress_emitted=False,
                        first_user_message_received=True,
                        is_agent_design_enabled=False,
                        last_active_time=None,
                    ),
                ),
                id=queue,
                task_queue=queue,
                execution_timeout=timedelta(hours=1),
            )
            if failing_activity == "send_followup_to_sandbox":
                await handle.signal(ProcessTaskWorkflow.send_followup_message, args=["try this", [], "msg-1"])
            await handle.result()

    failed = [s for s in statuses if s.status == "failed"]
    assert [(s.failed_activity_type, s.failed_activity_retry_state) for s in failed] == [
        (failing_activity, "NON_RETRYABLE_FAILURE")
    ]
