from dataclasses import dataclass
from datetime import timedelta
from functools import partial

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

from posthog.sync import database_sync_to_async
from posthog.temporal.common.utils import close_db_connections

from ..logic.docs_feedback_intake import run_docs_feedback_intake
from .docs_queue_workflow import enqueue_docs_request


@dataclass(frozen=True)
class DocsFeedbackInputs:
    run_id: str
    team_id: int


@activity.defn
@close_db_connections
async def take_docs_feedback_activity(inputs: DocsFeedbackInputs) -> list[str]:
    return await database_sync_to_async(run_docs_feedback_intake, thread_sensitive=False)(
        team_id=inputs.team_id,
        run_id=inputs.run_id,
        enqueue=partial(enqueue_docs_request, team_id=inputs.team_id),
    )


@workflow.defn(name="knowledge-writer-docs-feedback-intake")
class DocsFeedbackWorkflow:
    @workflow.run
    async def run(self, inputs: DocsFeedbackInputs) -> list[str]:
        return await workflow.execute_activity(
            take_docs_feedback_activity,
            inputs,
            start_to_close_timeout=timedelta(minutes=6),
            retry_policy=RetryPolicy(initial_interval=timedelta(seconds=30), backoff_coefficient=2, maximum_attempts=5),
        )
