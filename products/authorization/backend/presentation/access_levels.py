"""Resolve legacy access labels for display. Enforcement uses the authorization facade."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from posthog.scopes.catalog import APIScopeObject

    from products.access_control.backend.facade.user_access_control import AccessControlLevel, UserAccessControl


def object_access_levels(
    *,
    resource: "APIScopeObject",
    team_id: int,
    objects: Sequence[tuple[str, int | None]],
    access_control: "UserAccessControl",
) -> Mapping[str, "AccessControlLevel | None"]:
    if not objects:
        return {}
    team_access = access_control.for_team_ids([team_id]).get(team_id)
    return team_access.bulk_object_access_levels(resource, objects) if team_access is not None else {}
