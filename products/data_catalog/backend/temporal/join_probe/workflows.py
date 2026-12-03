import asyncio
from datetime import timedelta

from temporalio import common, workflow
from temporalio.exceptions import ActivityError

from posthog.temporal.common.base import PostHogWorkflow

with workflow.unsafe.imports_passed_through():
    from ...logic.join_probe import ProbeSource, ProbeSummary
    from .activities import list_sources_to_probe, probe_join_candidates

JOIN_PROBE_WORKFLOW_NAME = "data-catalog-join-probe"

# Each check stores its own result, so a second attempt continues with the candidates that are left.
_RETRY_POLICY = common.RetryPolicy(maximum_attempts=2, initial_interval=timedelta(minutes=1))
_CONCURRENT_SOURCES = 4


@workflow.defn(name=JOIN_PROBE_WORKFLOW_NAME)
class DataCatalogJoinProbeWorkflow(PostHogWorkflow):
    """One sweep over the sources with join candidates to check. A failed source does not stop the others."""

    inputs_optional = True

    @workflow.run
    async def run(self) -> dict[str, int]:
        sources = await workflow.execute_activity(
            list_sources_to_probe, start_to_close_timeout=timedelta(minutes=10), retry_policy=_RETRY_POLICY
        )
        slots = asyncio.Semaphore(_CONCURRENT_SOURCES)

        async def probe(source: ProbeSource) -> ProbeSummary | None:
            async with slots:
                try:
                    return await workflow.execute_activity(
                        probe_join_candidates,
                        source,
                        start_to_close_timeout=timedelta(hours=1),
                        retry_policy=_RETRY_POLICY,
                    )
                except ActivityError as error:
                    workflow.logger.warning(
                        "data_catalog_join_probe_source_failed",
                        extra={
                            "team_id": source.team_id,
                            "source_id": str(source.source_id),
                            "error": str(error.cause or error),
                        },
                    )
                    return None

        results = await asyncio.gather(*(probe(source) for source in sources))
        summaries = [result for result in results if result is not None]
        return {
            "sources": len(sources),
            "failed": len(sources) - len(summaries),
            "proposed": sum(summary.proposed for summary in summaries),
            "waiting": sum(summary.waiting for summary in summaries),
            "dropped": sum(summary.dropped for summary in summaries),
        }
