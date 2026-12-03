from typing import TYPE_CHECKING

from .activities import list_sources_to_probe, probe_join_candidates
from .workflows import DataCatalogJoinProbeWorkflow

if TYPE_CHECKING:
    from posthog.temporal.common.registration import ActivityDefinition

WORKFLOWS = [DataCatalogJoinProbeWorkflow]
ACTIVITIES: list[ActivityDefinition] = [list_sources_to_probe, probe_join_candidates]
