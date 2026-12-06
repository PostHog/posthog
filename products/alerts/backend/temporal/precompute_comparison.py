"""The stored series values comparisons of a recorded platform insight check.

A comparison can spend a minute building stored values. The evaluation workflow starts this workflow once the
check is recorded and its deliveries have started, so a comparison never holds back a notification. It decides
nothing, so one attempt is enough: a comparison lost to a worker that stopped is only a comparison.
"""

from typing import TYPE_CHECKING

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from posthog.temporal.common.base import PostHogWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

with workflow.unsafe.imports_passed_through():
    from posthog.temporal.common.utils import close_db_connections

    from products.alerts.backend.precompute_comparison_request import (
        PRECOMPUTE_COMPARISON_WORKFLOW,
        SHADOW_START_TO_CLOSE,
        PrecomputeComparisonInputs,
    )


@activity.defn(name="compare_platform_insight_series_values_activity")
@close_db_connections
def compare_platform_insight_precompute_activity(inputs: PrecomputeComparisonInputs) -> None:
    from products.alerts.backend.platform_source_cycle import compare_precompute_after_check  # noqa: PLC0415

    info = activity.info()
    compare_precompute_after_check(inputs, holder=f"{info.workflow_id}:{info.attempt}")


@workflow.defn(name=PRECOMPUTE_COMPARISON_WORKFLOW)
class InsightAlertPrecomputeComparisonWorkflow(PostHogWorkflow):
    inputs_cls = PrecomputeComparisonInputs

    @workflow.run
    async def run(self, inputs: PrecomputeComparisonInputs) -> None:
        try:
            await workflow.execute_activity(
                compare_platform_insight_precompute_activity,
                inputs,
                start_to_close_timeout=SHADOW_START_TO_CLOSE,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError:
            workflow.logger.warning("Could not compare a platform insight check with its stored series values")


PRECOMPUTE_COMPARISON_WORKFLOWS = [InsightAlertPrecomputeComparisonWorkflow]
PRECOMPUTE_COMPARISON_ACTIVITIES: list[ActivityDefinition] = [compare_platform_insight_precompute_activity]
