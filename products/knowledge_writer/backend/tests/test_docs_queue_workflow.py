import uuid
import asyncio
import threading
from datetime import timedelta

import pytest
from unittest.mock import call, patch

from django.conf import settings

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.knowledge_writer.backend.logic.intake import WriterLaunchDeferred, WriterRunTask, writer_task_of_run
from products.knowledge_writer.backend.temporal import (
    client as temporal_client,
    docs_queue_workflow,
)
from products.knowledge_writer.backend.temporal.docs_queue_workflow import (
    DocsQueueWorkflow,
    QueuedRequest,
    docs_queue_workflow_id,
    is_run_in_flight_activity,
    launch_queued_request_activity,
    recheck_docs_queue,
    signal_run_ended,
    start_docs_queue,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.models import Task, TaskRun


async def test_the_docs_queue_launches_one_request_per_run_and_a_recheck_frees_only_an_ended_run(
    monkeypatch,
) -> None:
    launched_request_jsons: list[str] = []
    database_outage = [ConnectionError()] * docs_queue_workflow.IN_FLIGHT_CHECK_ATTEMPTS
    in_flight_answers = iter([True, *database_outage, False, False])
    first_launched = threading.Event()
    outage_attempts = iter(range(docs_queue_workflow.LAUNCH_ATTEMPTS))

    def launch_queued_request(serialized_request: str, *, team_id: int, replacing_task_id=None) -> uuid.UUID:
        if next(outage_attempts, None) is not None:
            raise WriterLaunchDeferred("GitHub is down")
        launched_request_jsons.append(serialized_request)
        first_launched.set()
        return uuid.UUID(int=len(launched_request_jsons))

    def is_run_in_flight(task_id: uuid.UUID) -> bool:
        answer = next(in_flight_answers)
        if isinstance(answer, ConnectionError):
            raise answer
        return answer

    monkeypatch.setattr(docs_queue_workflow, "launch_queued_request", launch_queued_request)
    monkeypatch.setenv("KNOWLEDGE_WRITER_DOCS_REPOSITORY", "PostHog/posthog.com")
    ended = WriterRunTask(task_id=uuid.UUID(int=1), docs_repository="posthog/posthog.com")
    monkeypatch.setattr(docs_queue_workflow, "writer_task_of_run", lambda task_run_id, *, team_id: ended)
    monkeypatch.setattr(docs_queue_workflow, "is_run_in_flight", is_run_in_flight)
    monkeypatch.setattr(docs_queue_workflow, "LAUNCH_RETRY_INTERVAL", timedelta(milliseconds=1))
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            workflows=[DocsQueueWorkflow],
            activities=[launch_queued_request_activity, is_run_in_flight_activity],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            for dedupe_id in ("first", "second", "second", "third"):
                queued = QueuedRequest(dedupe_id=dedupe_id, request_json=dedupe_id)
                await start_docs_queue(queued, team_id=1, docs_repository="PostHog/posthog.com", client=env.client)
            assert await asyncio.to_thread(first_launched.wait, 10)
            await env.sleep(timedelta(days=1))
            launched_before_the_run_ended = list(launched_request_jsons)
            handle = env.client.get_workflow_handle(docs_queue_workflow_id("PostHog/posthog.com"))
            for _ in range(2):
                await recheck_docs_queue(env.client)
                await env.sleep(timedelta(hours=1))
            launched_after_a_recheck_in_flight = list(launched_request_jsons)
            await signal_run_ended(uuid.uuid4(), team_id=1, client=env.client)
            await env.sleep(timedelta(hours=1))
            for _ in range(2):
                await recheck_docs_queue(env.client)
                await env.sleep(timedelta(hours=1))
            await handle.result()

    assert (launched_before_the_run_ended, launched_after_a_recheck_in_flight) == (["first"], ["first"])
    assert launched_request_jsons == ["first", "second", "third"]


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
