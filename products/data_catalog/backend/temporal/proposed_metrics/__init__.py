from typing import TYPE_CHECKING

from .activities import (
    delete_expired_proposed_metrics,
    list_proposed_metrics_teams,
    report_proposed_metrics_run,
    suggest_for_team,
)
from .workflows import DataCatalogProposedMetricsWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [DataCatalogProposedMetricsWorkflow]
ACTIVITIES: list[ActivityDefinition] = [
    delete_expired_proposed_metrics,
    list_proposed_metrics_teams,
    suggest_for_team,
    report_proposed_metrics_run,
]
