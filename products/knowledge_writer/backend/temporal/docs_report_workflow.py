from dataclasses import dataclass
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

from posthog.sync import database_sync_to_async
from posthog.temporal.common.utils import close_db_connections

from ..facade.contracts import DocsReport
from ..logic.report_check import check_docs_report


@dataclass(frozen=True)
class DocsReportInputs:
    page_url: str
    comment: str
    team_id: int


@activity.defn
@close_db_connections
async def check_docs_report_activity(inputs: DocsReportInputs) -> str:
    outcome = await database_sync_to_async(check_docs_report, thread_sensitive=False)(
        DocsReport(page_url=inputs.page_url, comment=inputs.comment),
        team_id=inputs.team_id,
        check_id=activity.info().workflow_run_id or "",
    )
    return outcome.status


@workflow.defn(name="knowledge-writer-docs-report-check")
class DocsReportWorkflow:
    @workflow.run
    async def run(self, inputs: DocsReportInputs) -> str:
        return await workflow.execute_activity(
            check_docs_report_activity,
            inputs,
            start_to_close_timeout=timedelta(minutes=6),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
