import asyncio
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings

import structlog
from temporalio import activity, workflow
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy
from temporalio.exceptions import ActivityError

from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.utils import close_db_connections

from ..facade.contracts import PENDING_REQUEST_MAX_WAIT, DocsRequest
from ..logic.intake import launch_pending_request
from ..logic.records import request_json

logger = structlog.get_logger(__name__)

POLL_INTERVAL = timedelta(minutes=30)
MAX_POLLS = PENDING_REQUEST_MAX_WAIT // POLL_INTERVAL
LAUNCH_ATTEMPTS = 5
ACTIVITY_TIMEOUT = timedelta(minutes=5)
START_TIMEOUT_SECONDS = 2
KEEP_WAITING_STATUSES = frozenset({"waiting", "capped"})


class RequestStillWaiting(NonReportableError):
    pass


@dataclass(frozen=True)
class PendingRequestInputs:
    team_id: int
    dedupe_id: str
    request_json: str


def pending_request_workflow_id(dedupe_id: str) -> str:
    return f"knowledge_writer:pending:{dedupe_id}"


@activity.defn(name="knowledge-writer-poll-pending-request")
@close_db_connections
async def poll_pending_request_activity(inputs: PendingRequestInputs) -> None:
    outcome = await database_sync_to_async(launch_pending_request, thread_sensitive=False)(
        inputs.request_json, team_id=inputs.team_id, can_wait=True
    )
    if outcome.status in KEEP_WAITING_STATUSES:
        raise RequestStillWaiting(inputs.dedupe_id)


@activity.defn(name="knowledge-writer-launch-pending-request")
@close_db_connections
async def launch_pending_request_activity(inputs: PendingRequestInputs) -> None:
    await database_sync_to_async(launch_pending_request, thread_sensitive=False)(
        inputs.request_json, team_id=inputs.team_id, can_wait=False
    )


@workflow.defn(name="knowledge-writer-pending-request")
class PendingRequestWorkflow:
    @workflow.run
    async def run(self, inputs: PendingRequestInputs) -> None:
        if await is_launched_while_waiting(inputs):
            return
        await workflow.execute_activity(
            launch_pending_request_activity,
            inputs,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=LAUNCH_ATTEMPTS),
        )


async def is_launched_while_waiting(inputs: PendingRequestInputs) -> bool:
    try:
        await workflow.execute_activity(
            poll_pending_request_activity,
            inputs,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RetryPolicy(
                initial_interval=POLL_INTERVAL, backoff_coefficient=1.0, maximum_attempts=MAX_POLLS
            ),
        )
    except ActivityError:
        return False
    return True


def start_pending_request(request: DocsRequest, *, team_id: int) -> None:
    inputs = PendingRequestInputs(
        team_id=team_id, dedupe_id=request.dedupe_id, request_json=request_json.dump_json(request).decode()
    )
    asyncio.run(asyncio.wait_for(start_pending_request_workflow(inputs), START_TIMEOUT_SECONDS))


async def start_pending_request_workflow(inputs: PendingRequestInputs) -> None:
    client = await async_connect()
    await client.start_workflow(
        PendingRequestWorkflow.run,
        inputs,
        id=pending_request_workflow_id(inputs.dedupe_id),
        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    logger.info("knowledge_writer_pending_request_started", team_id=inputs.team_id, dedupe_id=inputs.dedupe_id)
