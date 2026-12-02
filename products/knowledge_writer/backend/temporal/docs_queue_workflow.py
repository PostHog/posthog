import asyncio
from dataclasses import field
from datetime import timedelta
from uuid import UUID

from django.conf import settings

import structlog
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.utils import close_db_connections

from ..logic.intake import WriterLaunchDeferred, launch_queued_request, task_id_of_run
from ..logic.records import DocsRequest, request_json
from ..settings import writer_settings

logger = structlog.get_logger(__name__)

ENQUEUE_SIGNAL = "enqueue"
RUN_ENDED_SIGNAL = "run_ended"
LAUNCH_ATTEMPTS = 5
LAUNCH_RETRY_INTERVAL = timedelta(minutes=1)
LAUNCH_RETRY_MAX_INTERVAL = timedelta(minutes=30)
LAUNCH_TIMEOUT = timedelta(minutes=5)
START_TIMEOUT_SECONDS = 2


@frozen
class QueuedRequest:
    dedupe_id: str
    request_json: str
    replacing_task_id: str | None = None


@frozen
class DocsQueueInputs:
    team_id: int
    docs_repository: str
    waiting: list[QueuedRequest] = field(default_factory=list)


@frozen
class LaunchQueuedInputs:
    team_id: int
    queued: QueuedRequest


def docs_queue_workflow_id(docs_repository: str) -> str:
    return f"knowledge_writer:docs_queue:{docs_repository.lower()}"


@activity.defn(name="knowledge-writer-launch-queued-request")
@close_db_connections
async def launch_queued_request_activity(inputs: LaunchQueuedInputs) -> str | None:
    replacing_task_id = UUID(inputs.queued.replacing_task_id) if inputs.queued.replacing_task_id else None
    try:
        task_id = await database_sync_to_async(launch_queued_request, thread_sensitive=False)(
            inputs.queued.request_json, team_id=inputs.team_id, replacing_task_id=replacing_task_id
        )
    except Exception as error:
        if activity.info().attempt < LAUNCH_ATTEMPTS:
            raise
        capture_exception(error, {"team_id": inputs.team_id, "dedupe_id": inputs.queued.dedupe_id})
        if isinstance(error, WriterLaunchDeferred):
            raise
        raise ApplicationError("the queued docs request could not be launched", non_retryable=True) from error
    return str(task_id) if task_id is not None else None


@workflow.defn(name="knowledge-writer-docs-queue")
class DocsQueueWorkflow:
    def __init__(self) -> None:
        self.waiting: list[QueuedRequest] = []
        self.ended_task_ids: set[str] = set()

    @workflow.signal(name=ENQUEUE_SIGNAL)
    def enqueue(self, queued: QueuedRequest) -> None:
        self.waiting = [*(waiting for waiting in self.waiting if waiting.dedupe_id != queued.dedupe_id), queued]

    @workflow.signal(name=RUN_ENDED_SIGNAL)
    def run_ended(self, task_id: str) -> None:
        self.ended_task_ids.add(task_id)

    @workflow.run
    async def run(self, inputs: DocsQueueInputs) -> None:
        queued_dedupe_ids = {waiting.dedupe_id for waiting in self.waiting}
        self.waiting = [
            *(carried for carried in inputs.waiting if carried.dedupe_id not in queued_dedupe_ids),
            *self.waiting,
        ]
        while self.waiting:
            queued = self.waiting.pop(0)
            task_id = await self.launch(LaunchQueuedInputs(team_id=inputs.team_id, queued=queued))
            if task_id is not None:
                await self.wait_for_run_end(task_id)
            if workflow.info().is_continue_as_new_suggested():
                await workflow.wait_condition(workflow.all_handlers_finished)
                workflow.continue_as_new(
                    DocsQueueInputs(
                        team_id=inputs.team_id, docs_repository=inputs.docs_repository, waiting=list(self.waiting)
                    )
                )

    async def wait_for_run_end(self, task_id: str) -> None:
        await workflow.wait_condition(lambda: task_id in self.ended_task_ids)

    async def launch(self, inputs: LaunchQueuedInputs) -> str | None:
        try:
            return await workflow.execute_activity(
                launch_queued_request_activity,
                inputs,
                start_to_close_timeout=LAUNCH_TIMEOUT,
                retry_policy=RetryPolicy(
                    initial_interval=LAUNCH_RETRY_INTERVAL, maximum_interval=LAUNCH_RETRY_MAX_INTERVAL
                ),
            )
        except ActivityError:
            workflow.logger.warning(
                "knowledge_writer_queued_request_not_launched", extra={"dedupe_id": inputs.queued.dedupe_id}
            )
            return None


def enqueue_docs_request(request: DocsRequest, *, team_id: int) -> None:
    writer = writer_settings()
    if writer is None:
        return
    queued = QueuedRequest(dedupe_id=request.dedupe_id, request_json=request_json.dump_json(request).decode())
    asyncio.run(
        asyncio.wait_for(
            start_docs_queue(queued, team_id=team_id, docs_repository=writer.docs_repository), START_TIMEOUT_SECONDS
        )
    )


async def start_docs_queue(
    queued: QueuedRequest, *, team_id: int, docs_repository: str, client: Client | None = None
) -> None:
    temporal = client or await async_connect()
    await temporal.start_workflow(
        DocsQueueWorkflow.run,
        DocsQueueInputs(team_id=team_id, docs_repository=docs_repository),
        id=docs_queue_workflow_id(docs_repository),
        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        start_signal=ENQUEUE_SIGNAL,
        start_signal_args=[queued],
    )
    logger.info("knowledge_writer_request_queued", team_id=team_id, dedupe_id=queued.dedupe_id)


async def signal_run_ended(task_run_id: UUID, *, team_id: int, client: Client | None = None) -> None:
    writer = writer_settings()
    task_id = await database_sync_to_async(task_id_of_run, thread_sensitive=False)(task_run_id, team_id=team_id)
    if writer is None or task_id is None:
        return
    temporal = client or await async_connect()
    handle = temporal.get_workflow_handle(docs_queue_workflow_id(writer.docs_repository))
    try:
        await handle.signal(DocsQueueWorkflow.run_ended, str(task_id))
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise
