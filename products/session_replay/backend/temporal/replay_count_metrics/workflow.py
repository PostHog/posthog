from dataclasses import replace
from datetime import timedelta

from temporalio import common, workflow

from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.utils import get_scheduled_start_time

from products.session_replay.backend.temporal.replay_count_metrics.activities import collect_replay_count_metrics
from products.session_replay.backend.temporal.replay_count_metrics.types import ReplayCountMetricsInput


@workflow.defn(name="replay-count-metrics")
class ReplayCountMetricsWorkflow(PostHogWorkflow):
    inputs_cls = ReplayCountMetricsInput
    inputs_optional = True

    @workflow.run
    async def run(self, input: ReplayCountMetricsInput) -> None:
        scheduled_time = (
            get_scheduled_start_time()
            if "TemporalScheduledStartTime" in workflow.info().search_attributes
            else workflow.info().workflow_start_time
        )
        await workflow.execute_activity(
            collect_replay_count_metrics,
            replace(input, scheduled_hour=scheduled_time.replace(minute=0, second=0, microsecond=0)),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=common.RetryPolicy(
                maximum_attempts=3,
                initial_interval=timedelta(seconds=30),
            ),
        )
