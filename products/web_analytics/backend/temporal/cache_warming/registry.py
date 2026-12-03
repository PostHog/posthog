from typing import TYPE_CHECKING

from products.web_analytics.backend.temporal.cache_warming.activities import (
    delete_run_queries_activity,
    publish_volume_floor_activity,
    select_warmable_queries_activity,
    warm_shard_activity,
)
from products.web_analytics.backend.temporal.cache_warming.workflows import WebAnalyticsCacheWarmingWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [WebAnalyticsCacheWarmingWorkflow]
ACTIVITIES: list[ActivityDefinition] = [
    publish_volume_floor_activity,
    select_warmable_queries_activity,
    warm_shard_activity,
    delete_run_queries_activity,
]
