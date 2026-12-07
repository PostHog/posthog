"""Which of the resources found for a references list the request's user may view."""

from collections.abc import Sequence

from posthog.resource_references.contracts import ReferencingResource

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action, ResourceType


def visible_to_viewer(
    groups: Sequence[tuple[ResourceType, Sequence[ReferencingResource]]],
) -> list[list[ReferencingResource]]:
    """For each group, in order, the resources the request's user may view. One batched check.

    A group pairs the access control type of its resources with the resources.
    """
    # A lookup can cover every environment of the project, and a check on an object does not check its
    # environment, so a resource in an environment the user is denied must fail a check on the environment.
    team_ids = sorted({resource.team_id for _, resources in groups for resource in resources})
    team_requests = [
        CheckRequest(resource=Resource(type=ResourceType.PROJECT, id=str(team_id)), action=Action.VIEW)
        for team_id in team_ids
    ]
    resource_requests = [
        CheckRequest(
            resource=Resource(
                type=access_type,
                id=resource.id,
                # Access rules are scoped to a team, so the project id carries the resource's own team.
                project_id=resource.team_id,
                created_by_id=resource.created_by_id,
            ),
            action=Action.VIEW,
        )
        for access_type, resources in groups
        for resource in resources
    ]
    if not resource_requests:
        return [[] for _ in groups]
    results = authorization.check([*team_requests, *resource_requests])
    visible_teams = {team_id for team_id, allowed in zip(team_ids, results) if allowed}
    allowed = iter(results[len(team_requests) :])
    return [
        [resource for resource in resources if next(allowed) and resource.team_id in visible_teams]
        for _, resources in groups
    ]
