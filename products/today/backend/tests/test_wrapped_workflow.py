import uuid
from collections.abc import AsyncIterator

import pytest

from django.conf import settings

import pytest_asyncio
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.today.backend.temporal.inputs import WRAPPED_WORKFLOW_NAME, ComputeWrappedInputs, WrappedStatsInputs
from products.today.backend.temporal.workflows import ComputeTodayWrappedWorkflow


@pytest_asyncio.fixture(scope="module")
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken,expected",
    [
        pytest.param(None, ["detect", "stats:web_analytics", "narration", "voice", "finalize"], id="every step"),
        pytest.param("voice", ["detect", "stats:web_analytics", "narration", "voice", "finalize"], id="no voice"),
        pytest.param("stats", ["detect", "stats:web_analytics", "stats:web_analytics", "fail"], id="no numbers"),
    ],
)
async def test_wrapped_is_ready_without_a_voice_and_failed_without_numbers(
    environment: WorkflowEnvironment, broken: str | None, expected: list[str]
) -> None:
    steps: list[str] = []

    def step(name: str) -> None:
        steps.append(name)
        if name.split(":")[0] == broken:
            raise ApplicationError(f"{name} failed.")

    @activity.defn(name="detect_wrapped_products_activity")
    async def detect(inputs: ComputeWrappedInputs) -> list[str]:
        step("detect")
        return ["web_analytics"]

    @activity.defn(name="fetch_wrapped_stats_activity")
    async def fetch(inputs: WrappedStatsInputs) -> None:
        step(f"stats:{','.join(inputs.products)}")

    @activity.defn(name="write_wrapped_narration_activity")
    async def narrate(inputs: ComputeWrappedInputs) -> None:
        step("narration")

    @activity.defn(name="voice_wrapped_narration_activity")
    async def voice(inputs: ComputeWrappedInputs) -> None:
        step("voice")

    @activity.defn(name="finalize_wrapped_activity")
    async def finalize(inputs: ComputeWrappedInputs) -> None:
        step("finalize")

    @activity.defn(name="fail_wrapped_activity")
    async def fail(inputs: ComputeWrappedInputs) -> None:
        step("fail")

    async with Worker(
        environment.client,
        task_queue=settings.GENERAL_PURPOSE_TASK_QUEUE,
        workflows=[ComputeTodayWrappedWorkflow],
        activities=[detect, fetch, narrate, voice, finalize, fail],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        run = environment.client.execute_workflow(
            WRAPPED_WORKFLOW_NAME,
            ComputeWrappedInputs(team_id=1, wrapped_id="w-1"),
            id=str(uuid.uuid4()),
            task_queue=settings.GENERAL_PURPOSE_TASK_QUEUE,
        )
        if broken == "stats":
            with pytest.raises(WorkflowFailureError):
                await run
        else:
            await run

    assert steps == expected
