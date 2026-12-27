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

    from products.alerts.backend.platform_series_values_shadow_detail import (
        SERIES_VALUES_SHADOW_WORKFLOW,
        SHADOW_START_TO_CLOSE,
        SeriesValuesShadowInputs,
    )


@activity.defn
@close_db_connections
def compare_platform_insight_series_values_activity(inputs: SeriesValuesShadowInputs) -> None:
    from products.alerts.backend.platform_source_cycle import compare_series_values_after_check  # noqa: PLC0415

    info = activity.info()
    compare_series_values_after_check(inputs, holder=f"{info.workflow_id}:{info.attempt}")


@workflow.defn(name=SERIES_VALUES_SHADOW_WORKFLOW)
class InsightAlertSeriesValuesShadowWorkflow(PostHogWorkflow):
    inputs_cls = SeriesValuesShadowInputs

    @workflow.run
    async def run(self, inputs: SeriesValuesShadowInputs) -> None:
        try:
            await workflow.execute_activity(
                compare_platform_insight_series_values_activity,
                inputs,
                start_to_close_timeout=SHADOW_START_TO_CLOSE,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError:
            workflow.logger.warning("Could not compare a platform insight check with its stored series values")


SERIES_VALUES_SHADOW_WORKFLOWS = [InsightAlertSeriesValuesShadowWorkflow]
SERIES_VALUES_SHADOW_ACTIVITIES: list[ActivityDefinition] = [compare_platform_insight_series_values_activity]
