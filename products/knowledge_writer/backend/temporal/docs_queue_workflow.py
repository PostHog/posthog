import asyncio
from dataclasses import field
from datetime import timedelta
from typing import Any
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

from ..feature_flags import WriterFlagUnreadable
from ..logic.caps import in_flight_task_ids
from ..logic.intake import (
    WriterLaunchDeferred,
    launch_queued_requests,
    queued_launch,
    request_task_ids,
    writer_task_of_run,
)
from ..logic.pull_requests import is_stack_refused
from ..logic.records import DocsRequest, older_release_request_json, task_requests, withheld_fields
from ..settings import docs_source, writer_settings

logger = structlog.get_logger(__name__)

ENQUEUE_SIGNAL = "enqueue"
RUN_ENDED_SIGNAL = "run_ended"
RECHECK_SIGNAL = "recheck"
LAUNCH_ATTEMPTS = 5
LAUNCH_RETRY_INTERVAL = timedelta(minutes=1)
LAUNCH_RETRY_MAX_INTERVAL = timedelta(minutes=30)
LAUNCH_TIMEOUT = timedelta(minutes=5)
IN_FLIGHT_CHECK_TIMEOUT = timedelta(minutes=1)
IN_FLIGHT_CHECK_ATTEMPTS = 3
START_TIMEOUT_SECONDS = 2
MAX_BATCH_REQUESTS = 20


class DocsQueueBacklog(Exception):
    pass


@frozen
class QueuedRequest:
    dedupe_id: str
    request_json: str
    replacing_task_id: str | None = None
    withheld_fields: dict[str, Any] = field(default_factory=dict)


@frozen
class DocsQueueInputs:
    team_id: int
    docs_repository: str
    waiting: list[QueuedRequest] = field(default_factory=list)


@frozen
class LaunchQueuedInputs:
    team_id: int
    queued: list[QueuedRequest]


@frozen
class LaunchedBatch:
    task_id: str | None = None
    held_back_dedupe_ids: list[str] = field(default_factory=list)


@frozen
class QueueHold:
    task_id: str
    waiting_count: int


def docs_queue_workflow_id(docs_repository: str) -> str:
    return f"knowledge_writer:docs_queue:{docs_repository.lower()}"


@activity.defn(name="knowledge-writer-launch-queued-requests")
@close_db_connections
async def launch_queued_requests_activity(inputs: LaunchQueuedInputs) -> LaunchedBatch:
    try:
        queued = [
            queued_launch(
                waiting.request_json,
                withheld_fields=waiting.withheld_fields,
                replacing_task_id=UUID(waiting.replacing_task_id) if waiting.replacing_task_id else None,
            )
            for waiting in inputs.queued
        ]
        launched = await database_sync_to_async(launch_queued_requests, thread_sensitive=False)(
            queued, team_id=inputs.team_id
        )
    except Exception as error:
        if activity.info().attempt < LAUNCH_ATTEMPTS:
            raise
        dedupe_ids = [waiting.dedupe_id for waiting in inputs.queued]
        capture_exception(error, {"team_id": inputs.team_id, "dedupe_ids": dedupe_ids})
        if isinstance(error, (WriterLaunchDeferred, WriterFlagUnreadable)):
            raise
        raise ApplicationError("the queued docs requests could not be launched", non_retryable=True) from error
    task_id = launched.outcome.task_id if launched.outcome.status == "started" else None
    return LaunchedBatch(
        task_id=str(task_id) if task_id is not None else None,
        held_back_dedupe_ids=list(launched.held_back_dedupe_ids),
    )


def is_run_in_flight(task_id: UUID) -> bool:
    writer = writer_settings()
    return writer is None or task_id in in_flight_task_ids(writer)


def alert_backlog_behind(hold: QueueHold) -> None:
    if hold.waiting_count <= MAX_BATCH_REQUESTS:
        return
    logger.warning("knowledge_writer_docs_queue_backlog", task_id=hold.task_id, waiting_count=hold.waiting_count)
    capture_exception(
        DocsQueueBacklog("a writer run still holds the docs queue and more requests wait than one run takes"),
        {"task_id": hold.task_id, "waiting_count": hold.waiting_count},
    )


@activity.defn(name="knowledge-writer-is-run-in-flight")
@close_db_connections
async def is_run_in_flight_activity(hold: QueueHold) -> bool:
    try:
        is_in_flight = await database_sync_to_async(is_run_in_flight, thread_sensitive=False)(UUID(hold.task_id))
    except Exception:
        if activity.info().attempt >= IN_FLIGHT_CHECK_ATTEMPTS:
            alert_backlog_behind(hold)
        raise
    if is_in_flight:
        alert_backlog_behind(hold)
    return is_in_flight


@workflow.defn(name="knowledge-writer-docs-queue")
class DocsQueueWorkflow:
    def __init__(self) -> None:
        self.waiting: list[QueuedRequest] = []
        self.ended_task_ids: set[str] = set()
        self.launching_alone_dedupe_ids: set[str] = set()
        self.is_recheck_requested = False

    @workflow.signal(name=ENQUEUE_SIGNAL)
    def enqueue(self, queued: QueuedRequest) -> None:
        self.waiting = [*(waiting for waiting in self.waiting if waiting.dedupe_id != queued.dedupe_id), queued]

    @workflow.signal(name=RUN_ENDED_SIGNAL)
    def run_ended(self, task_id: str) -> None:
        self.ended_task_ids.add(task_id)

    @workflow.signal(name=RECHECK_SIGNAL)
    def recheck(self) -> None:
        self.is_recheck_requested = True

    @workflow.run
    async def run(self, inputs: DocsQueueInputs) -> None:
        queued_dedupe_ids = {waiting.dedupe_id for waiting in self.waiting}
        self.waiting = [
            *(carried for carried in inputs.waiting if carried.dedupe_id not in queued_dedupe_ids),
            *self.waiting,
        ]
        while self.waiting:
            batch = self.next_batch()
            self.waiting = [queued for queued in self.waiting if queued not in batch]
            launched = await self.launch(LaunchQueuedInputs(team_id=inputs.team_id, queued=batch))
            if launched is None:
                launched = self.hold_back_failed_batch(batch)
            requeued_dedupe_ids = {waiting.dedupe_id for waiting in self.waiting}
            still_waiting_dedupe_ids = set(launched.held_back_dedupe_ids) - requeued_dedupe_ids
            self.waiting = [
                *(queued for queued in batch if queued.dedupe_id in still_waiting_dedupe_ids),
                *self.waiting,
            ]
            if launched.task_id is not None:
                await self.wait_for_run_end(launched.task_id)
            if workflow.info().is_continue_as_new_suggested():
                await workflow.wait_condition(workflow.all_handlers_finished)
                workflow.continue_as_new(
                    DocsQueueInputs(
                        team_id=inputs.team_id, docs_repository=inputs.docs_repository, waiting=list(self.waiting)
                    )
                )

    async def wait_for_run_end(self, task_id: str) -> None:
        self.is_recheck_requested = False
        while task_id not in self.ended_task_ids:
            await workflow.wait_condition(lambda: task_id in self.ended_task_ids or self.is_recheck_requested)
            if not self.is_recheck_requested:
                return
            self.is_recheck_requested = False
            if not await self.is_in_flight(task_id):
                return

    async def is_in_flight(self, task_id: str) -> bool:
        try:
            return await workflow.execute_activity(
                is_run_in_flight_activity,
                QueueHold(task_id=task_id, waiting_count=len(self.waiting)),
                start_to_close_timeout=IN_FLIGHT_CHECK_TIMEOUT,
                retry_policy=RetryPolicy(maximum_attempts=IN_FLIGHT_CHECK_ATTEMPTS),
            )
        except ActivityError:
            workflow.logger.warning("knowledge_writer_in_flight_check_failed", extra={"task_id": task_id})
            return True

    def hold_back_failed_batch(self, batch: list[QueuedRequest]) -> LaunchedBatch:
        if len(batch) == 1:
            return LaunchedBatch()
        dedupe_ids = [queued.dedupe_id for queued in batch]
        self.launching_alone_dedupe_ids.update(dedupe_ids)
        return LaunchedBatch(held_back_dedupe_ids=dedupe_ids)

    def next_batch(self) -> list[QueuedRequest]:
        if self.waiting[0].dedupe_id in self.launching_alone_dedupe_ids:
            return self.waiting[:1]
        batchable = [queued for queued in self.waiting if queued.dedupe_id not in self.launching_alone_dedupe_ids]
        return batchable[:MAX_BATCH_REQUESTS]

    async def launch(self, inputs: LaunchQueuedInputs) -> LaunchedBatch | None:
        try:
            return await workflow.execute_activity(
                launch_queued_requests_activity,
                inputs,
                start_to_close_timeout=LAUNCH_TIMEOUT,
                retry_policy=RetryPolicy(
                    initial_interval=LAUNCH_RETRY_INTERVAL, maximum_interval=LAUNCH_RETRY_MAX_INTERVAL
                ),
            )
        except ActivityError:
            workflow.logger.warning(
                "knowledge_writer_queued_requests_not_launched",
                extra={"dedupe_ids": [waiting.dedupe_id for waiting in inputs.queued]},
            )
            return None


def enqueue_docs_request(request: DocsRequest, *, team_id: int, replacing_task_id: UUID | None = None) -> None:
    writer = writer_settings()
    if writer is None:
        return
    queued = QueuedRequest(
        dedupe_id=request.dedupe_id,
        request_json=older_release_request_json(request),
        withheld_fields=withheld_fields(request),
        replacing_task_id=str(replacing_task_id) if replacing_task_id is not None else None,
    )
    asyncio.run(
        asyncio.wait_for(
            start_docs_queue(queued, team_id=team_id, docs_repository=writer.docs_repository), START_TIMEOUT_SECONDS
        )
    )


def enqueue_reruns(task_id: UUID, *, team_id: int) -> None:
    writer = writer_settings()
    if writer is None:
        return
    for request in task_requests(task_id, team_id):
        if task_id in request_task_ids(request.dedupe_id, writer):
            enqueue_docs_request(request, team_id=team_id, replacing_task_id=task_id)


def try_enqueue_reruns(task_id: UUID, *, team_id: int) -> None:
    try:
        enqueue_reruns(task_id, team_id=team_id)
    except Exception as error:
        logger.warning("knowledge_writer_reruns_not_queued", task_id=str(task_id), error_type=type(error).__name__)
        capture_exception(error, {"team_id": team_id, "task_id": str(task_id)})


def enqueue_reruns_of_refused_stack(task_run_id: UUID, *, team_id: int) -> None:
    ended = writer_task_of_run(task_run_id, team_id=team_id)
    if ended is not None and is_stack_refused(ended.task_id, team_id):
        enqueue_reruns(ended.task_id, team_id=team_id)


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
    ended = await database_sync_to_async(writer_task_of_run, thread_sensitive=False)(task_run_id, team_id=team_id)
    if ended is not None:
        await signal_docs_queue(ended.docs_repository, RUN_ENDED_SIGNAL, str(ended.task_id), client=client)


async def recheck_docs_queue(client: Client) -> None:
    source = docs_source()
    if source is not None:
        await signal_docs_queue(source.docs_repository, RECHECK_SIGNAL, client=client)


async def signal_docs_queue(
    docs_repository: str, signal_name: str, *signal_args: str, client: Client | None = None
) -> None:
    temporal = client or await async_connect()
    handle = temporal.get_workflow_handle(docs_queue_workflow_id(docs_repository))
    try:
        await handle.signal(signal_name, args=signal_args)
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise
