"""
Temporal wiring for endpoints.

Re-exports the hooks the data-modeling Temporal workflow calls around
endpoint-backed saved queries: rebuilding the executable HogQL before each
materialization run, and updating the materialization-readiness cache on
completion/failure. Heavy imports (HogQL) ride along, same as the direct
imports they replace — keep this module off config-only import paths.
"""

from posthog.temporal.common.registration import TemporalRegistration

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.endpoints.backend.logic.materialization import OrphanedEndpointSavedQueryError, prepare_executable_query
from products.endpoints.backend.logic.materialization_dependencies import EndpointMaterializationDependencyService
from products.endpoints.backend.rate_limit import update_materialization_ready_for_saved_query

__all__ = [
    "OrphanedEndpointSavedQueryError",
    "check_orphaned_saved_query_deletable",
    "prepare_executable_query",
    "update_materialization_ready_for_saved_query",
]


def check_orphaned_saved_query_deletable(saved_query: DataWarehouseSavedQuery) -> None:
    """Raise HasDependentsError when a DAG edge, saved query or active endpoint still reads the saved query."""
    EndpointMaterializationDependencyService(saved_query.team_id).check_orphan_deletable(saved_query)


# Endpoints hosts no workflow or schedule of its own: the data-modeling workflow calls the hooks above.
TEMPORAL = TemporalRegistration()
