import uuid
import asyncio
import threading
from datetime import timedelta

import pytest
from unittest.mock import call, patch

from django.conf import settings

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.knowledge_writer.backend.facade.contracts import IntakeOutcome
from products.knowledge_writer.backend.facade.enums import DocsChangeKind, DocsRequestSource
from products.knowledge_writer.backend.feature_flags import WriterFlagUnreadable
from products.knowledge_writer.backend.logic.intake import (
    BatchLaunch,
    QueuedLaunch,
    WriterLaunchDeferred,
    WriterRunTask,
    writer_task_of_run,
)
from products.knowledge_writer.backend.logic.records import DocsRequest, request_json
from products.knowledge_writer.backend.temporal import (
    client as temporal_client,
    docs_queue_workflow,
)
from products.knowledge_writer.backend.temporal.docs_queue_workflow import (
    DocsQueueBacklog,
    DocsQueueWorkflow,
    QueuedRequest,
    docs_queue_workflow_id,
    is_run_in_flight_activity,
    launch_queued_requests_activity,
    recheck_docs_queue,
    signal_run_ended,
    start_docs_queue,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.models import Task, TaskRun


def _queued(dedupe_id: str) -> QueuedRequest:
    request = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        source_url="https://github.com/PostHog/posthog/commit/abc",
        evidence="",
        change_kind=DocsChangeKind.UPDATE,
        suggested_page_urls=(),
        trigger_instructions="",
        dedupe_id=f"knowledge_writer:repo_merge:{dedupe_id}",
    )
    return QueuedRequest(dedupe_id=request.dedupe_id, request_json=request_json.dump_json(request).decode())


async def test_the_docs_queue_batches_up_to_max_batch_requests_and_a_recheck_frees_an_ended_run_or_reports_a_backlog(
    monkeypatch,
) -> None:
    launched_batches: list[list[str]] = []
    backlog_reports: list[dict[str, object]] = []
    database_outage = [ConnectionError()] * docs_queue_workflow.IN_FLIGHT_CHECK_ATTEMPTS
    scripted_answers: list[bool | ConnectionError] = [True, *database_outage, False, False]
    in_flight_answers = iter(scripted_answers)
    first_launched = threading.Event()
    deferred_launches = [WriterLaunchDeferred("GitHub is down")] * docs_queue_workflow.LAUNCH_ATTEMPTS
    outages = iter([*deferred_launches, WriterFlagUnreadable("knowledge-writer")])

    def launch_queued_requests(queued: list[QueuedLaunch], *, team_id: int) -> BatchLaunch:
        outage = next(outages, None)
        if outage is not None:
            raise outage
        dedupe_ids = [launch.request.dedupe_id.rsplit(":", 1)[1] for launch in queued]
        if "unlaunchable" in dedupe_ids:
            raise ValueError("a request no attempt can launch")
        launched_batches.append(dedupe_ids)
        first_launched.set()
        task_id = uuid.UUID(int=len(launched_batches))
        return BatchLaunch(outcome=IntakeOutcome(status="started", task_id=task_id))

    def capture_exception(error: Exception, additional_properties: dict[str, object]) -> None:
        if isinstance(error, DocsQueueBacklog):
            backlog_reports.append(additional_properties)

    def is_run_in_flight(task_id: uuid.UUID) -> bool:
        answer = next(in_flight_answers)
        if isinstance(answer, ConnectionError):
            raise answer
        return answer

    monkeypatch.setattr(docs_queue_workflow, "launch_queued_requests", launch_queued_requests)
    monkeypatch.setenv("KNOWLEDGE_WRITER_DOCS_REPOSITORY", "PostHog/posthog.com")
    ended = WriterRunTask(task_id=uuid.UUID(int=1), docs_repository="posthog/posthog.com")
    monkeypatch.setattr(docs_queue_workflow, "writer_task_of_run", lambda task_run_id, *, team_id: ended)
    monkeypatch.setattr(docs_queue_workflow, "is_run_in_flight", is_run_in_flight)
    monkeypatch.setattr(docs_queue_workflow, "capture_exception", capture_exception)
    monkeypatch.setattr(docs_queue_workflow, "LAUNCH_RETRY_INTERVAL", timedelta(milliseconds=1))
    monkeypatch.setattr(docs_queue_workflow, "MAX_BATCH_REQUESTS", 2)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            workflows=[DocsQueueWorkflow],
            activities=[launch_queued_requests_activity, is_run_in_flight_activity],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            await start_docs_queue(
                _queued("first"), team_id=1, docs_repository="PostHog/posthog.com", client=env.client
            )
            assert await asyncio.to_thread(first_launched.wait, 10)
            for dedupe_id in ("second", "second", "third", "fourth"):
                await start_docs_queue(
                    _queued(dedupe_id), team_id=1, docs_repository="PostHog/posthog.com", client=env.client
                )
            await env.sleep(timedelta(days=1))
            launched_before_the_run_ended = list(launched_batches)
            handle = env.client.get_workflow_handle(docs_queue_workflow_id("PostHog/posthog.com"))
            for _ in range(2):
                await recheck_docs_queue(env.client)
                await env.sleep(timedelta(hours=1))
            launched_after_a_recheck_in_flight = list(launched_batches)
            await signal_run_ended(uuid.uuid4(), team_id=1, client=env.client)
            await env.sleep(timedelta(hours=1))
            await start_docs_queue(
                _queued("unlaunchable"), team_id=1, docs_repository="PostHog/posthog.com", client=env.client
            )
            for _ in range(2):
                await recheck_docs_queue(env.client)
                await env.sleep(timedelta(hours=1))
            await handle.result()

    assert (launched_before_the_run_ended, launched_after_a_recheck_in_flight) == ([["first"]], [["first"]])
    assert launched_batches == [["first"], ["second", "third"], ["fourth"]]
    assert backlog_reports == [{"task_id": str(uuid.UUID(int=1)), "waiting_count": 3}] * 2


@pytest.mark.django_db
@pytest.mark.parametrize("status, frees_the_queue", [("failed", True), ("cancelled", True), ("in_progress", False)])
def test_a_run_that_ends_before_publish_frees_the_docs_queue(
    team, user, django_capture_on_commit_callbacks, status: str, frees_the_queue: bool
) -> None:
    task = Task.objects.create(
        team=team,
        created_by=user,
        title="docs",
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        repository="posthog/posthog.com",
    )
    run = TaskRun.objects.create(team=team, task=task)
    with (
        patch.object(temporal_client, "report_task_ended") as report_task_ended,
        django_capture_on_commit_callbacks(execute=True),
    ):
        run.status = status
        run.save(update_fields=["status"])

    ended = WriterRunTask(task_id=task.id, docs_repository="posthog/posthog.com")
    reported = call(ended.task_id, docs_repository=ended.docs_repository)
    assert report_task_ended.call_args_list == ([reported] if frees_the_queue else [])
    assert writer_task_of_run(run.id, team_id=team.id) == ended
