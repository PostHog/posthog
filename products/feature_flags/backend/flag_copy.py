"""The write that the copy of a flag to another project and the replication of a flag share."""

from typing import Any

from posthog.models import Team

from products.feature_flags.backend.facade.api import create_flag, update_flag
from products.feature_flags.backend.models.feature_flag import FeatureFlag

# Serializer context for a write that the replication sync makes. It sets the replica's condition IDs itself.
REPLICATION_SYNC_CONTEXT_KEY = "replication_sync"


def write_flag_to_project(
    existing_flag: FeatureFlag | None,
    flag_data: dict[str, Any],
    *,
    team: Team,
    user: Any,
    request: Any | None = None,
    replication_sync: bool = False,
) -> FeatureFlag:
    """Create the flag in ``team``, or update ``existing_flag`` there, from another project's flag.

    The payload holds the other project's fields, so the target project's own tag and evaluation context
    requirements can't apply to it. ``replication_sync`` marks a write of a replica by its source's sync.
    """
    exemption = {"skip_team_flag_requirements": True, REPLICATION_SYNC_CONTEXT_KEY: replication_sync}
    if existing_flag is not None:
        return update_flag(
            existing_flag, flag_data, team=team, user=user, request=request, serializer_context=exemption
        )
    return create_flag(flag_data, team=team, user=user, request=request, serializer_context=exemption)
