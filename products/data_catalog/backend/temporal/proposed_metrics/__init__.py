from typing import TYPE_CHECKING

from .activities import list_proposed_metrics_teams, suggest_for_team
from .workflows import DataCatalogProposedMetricsWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [DataCatalogProposedMetricsWorkflow]
ACTIVITIES: list[ActivityDefinition] = [list_proposed_metrics_teams, suggest_for_team]
