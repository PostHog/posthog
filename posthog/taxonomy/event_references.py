"""The resources of every product that use an event, read through those products' facades on request."""

import time
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TypeVar

import posthoganalytics

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.resource_references.contracts import (
    EventMatch,
    ReferencingResource,
    ResourceReference,
    ResourceReferenceType,
)
from posthog.resource_references.creators import resource_creators

from products.actions.backend.facade import api as actions_api
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.cdp.backend.facade import api as cdp_api
from products.cohorts.backend.facade import api as cohorts_api
from products.experiments.backend.facade import api as experiments_api
from products.product_analytics.backend.facade import api as product_analytics_api
from products.surveys.backend.facade import api as surveys_api
from products.workflows.backend.facade import api as workflows_api

# The most references one event lists, across every resource type. The action references endpoint lists as many.
REFERENCE_CAP = 50

T = TypeVar("T")


@frozen
class _ReferenceKind:
    type: ResourceReferenceType
    access_type: ResourceType
    read_scope: str
    url: Callable[[str], str]


# In the order the response lists them.
_KINDS: tuple[_ReferenceKind, ...] = (
    _ReferenceKind(
        type=ResourceReferenceType.INSIGHT,
        access_type=ResourceType.INSIGHT,
        read_scope="insight:read",
        url=lambda id: f"/insights/{id}",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.EXPERIMENT,
        access_type=ResourceType.EXPERIMENT,
        read_scope="experiment:read",
        url=lambda id: f"/experiments/{id}",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.SHARED_METRIC,
        access_type=ResourceType.EXPERIMENT_SAVED_METRIC,
        read_scope="experiment_saved_metric:read",
        url=lambda id: f"/experiments/shared-metrics/{id}",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.ACTION,
        access_type=ResourceType.ACTION,
        read_scope="action:read",
        url=lambda id: f"/data-management/actions/{id}",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.COHORT,
        access_type=ResourceType.COHORT,
        read_scope="cohort:read",
        url=lambda id: f"/cohorts/{id}",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.HOG_FUNCTION,
        access_type=ResourceType.HOG_FUNCTION,
        read_scope="hog_function:read",
        url=lambda id: f"/functions/{id}",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.WORKFLOW,
        access_type=ResourceType.HOG_FLOW,
        read_scope="hog_flow:read",
        url=lambda id: f"/workflows/{id}/workflow",
    ),
    _ReferenceKind(
        type=ResourceReferenceType.SURVEY,
        access_type=ResourceType.SURVEY,
        read_scope="survey:read",
        url=lambda id: f"/surveys/{id}",
    ),
)

# The API scope a token needs to see each type, the scope that type's own endpoints require.
REFERENCE_READ_SCOPES: Mapping[ResourceReferenceType, str] = {kind.type: kind.read_scope for kind in _KINDS}


def take_round_robin(groups: Sequence[Sequence[T]], cap: int) -> list[list[T]]:
    """The first items of each group, taken one per group in turn until `cap` items are taken.

    Every group with an item keeps at least one when the cap allows, so many insights cannot crowd out
    the one experiment that uses the event.
    """
    taken: list[list[T]] = [[] for _ in groups]
    total = 0
    depth = 0
    while total < cap:
        took_any = False
        for index, group in enumerate(groups):
            if depth < len(group) and total < cap:
                taken[index].append(group[depth])
                total += 1
                took_any = True
        if not took_any:
            break
        depth += 1
    return taken


def _record_lookup_duration(reference_type: ResourceReferenceType, duration_ms: float) -> None:
    client = posthoganalytics.default_client
    if client is None:
        return
    try:
        client.metrics.histogram(
            "event_definition.references.lookup.duration",
            duration_ms,
            unit="ms",
            attributes={"type": reference_type.value},
        )
    except Exception:
        # A metric that fails to record must not fail the request.
        pass


def _timed(
    reference_type: ResourceReferenceType, lookup: Callable[[], list[ReferencingResource]]
) -> list[ReferencingResource]:
    start = time.perf_counter()
    try:
        return lookup()
    finally:
        _record_lookup_duration(reference_type, (time.perf_counter() - start) * 1000)


def _lookup_all(
    team: Team, event: str, types: Collection[ResourceReferenceType]
) -> Mapping[ResourceReferenceType, list[ReferencingResource]]:
    project_id = team.project_id
    # The event's actions, found once and passed to every product, so no product repeats the lookup.
    actions = _timed(
        ResourceReferenceType.ACTION, lambda: actions_api.actions_using_event(project_id=project_id, event=event)
    )
    match = EventMatch(event=event, action_ids=tuple(int(action.id) for action in actions))

    lookups: dict[ResourceReferenceType, Callable[[], list[ReferencingResource]]] = {
        ResourceReferenceType.INSIGHT: lambda: product_analytics_api.insights_referencing_event(
            project_id=project_id, event=event, limit=REFERENCE_CAP
        ),
        ResourceReferenceType.EXPERIMENT: lambda: experiments_api.experiments_referencing_event(
            project_id=project_id, match=match, limit=REFERENCE_CAP
        ),
        ResourceReferenceType.SHARED_METRIC: lambda: experiments_api.shared_metrics_referencing_event(
            project_id=project_id, match=match, limit=REFERENCE_CAP
        ),
        ResourceReferenceType.COHORT: lambda: cohorts_api.cohorts_referencing_event(
            project_id=project_id, match=match, limit=REFERENCE_CAP
        ),
        ResourceReferenceType.HOG_FUNCTION: lambda: cdp_api.hog_functions_referencing_event(
            team_id=team.id, match=match, limit=REFERENCE_CAP
        ),
        ResourceReferenceType.WORKFLOW: lambda: workflows_api.workflows_referencing_event(
            team_id=team.id, match=match, limit=REFERENCE_CAP
        ),
        ResourceReferenceType.SURVEY: lambda: surveys_api.surveys_referencing_event(
            project_id=project_id, match=match, limit=REFERENCE_CAP
        ),
    }
    found = {
        reference_type: _timed(reference_type, lookup) if reference_type in types else []
        for reference_type, lookup in lookups.items()
    }
    # Every action feeds the match, but only as many as the other types fetch are listed, so the
    # access check stays bounded when an event has thousands of actions.
    found[ResourceReferenceType.ACTION] = actions[:REFERENCE_CAP] if ResourceReferenceType.ACTION in types else []
    return found


def _visible(found: Mapping[ResourceReferenceType, list[ReferencingResource]]) -> list[list[ReferencingResource]]:
    """The resources of each kind, in `_KINDS` order, that the request's user may view. One batched check."""
    # The lookups cover every environment of the project, and a check on an object does not check its
    # environment, so a resource in an environment the user is denied must fail a check on the environment.
    team_ids = sorted({resource.team_id for kind in _KINDS for resource in found[kind.type]})
    team_requests = [
        CheckRequest(resource=Resource(type=ResourceType.PROJECT, id=str(team_id)), action=Action.VIEW)
        for team_id in team_ids
    ]
    resource_requests = [
        CheckRequest(
            resource=Resource(
                type=kind.access_type,
                id=resource.id,
                # Access rules are scoped to a team, so the project id carries the resource's own team.
                project_id=resource.team_id,
                created_by_id=resource.created_by_id,
            ),
            action=Action.VIEW,
        )
        for kind in _KINDS
        for resource in found[kind.type]
    ]
    if not resource_requests:
        return [[] for _ in _KINDS]
    results = authorization.check([*team_requests, *resource_requests])
    visible_teams = {team_id for team_id, allowed in zip(team_ids, results) if allowed}
    allowed = iter(results[len(team_requests) :])
    return [
        [resource for resource in found[kind.type] if next(allowed) and resource.team_id in visible_teams]
        for kind in _KINDS
    ]


def find_event_references(
    *, team: Team, event: str, types: Collection[ResourceReferenceType] = frozenset(ResourceReferenceType)
) -> list[ResourceReference]:
    """The resources that use the event, directly or through one of its actions, 50 at most.

    Deleted and archived resources are left out, and so are the ones the viewer cannot see. Only `types` are
    looked up. When more than 50 match, each type keeps a share of the 50.
    """
    found = _lookup_all(team, event, types)
    picked = take_round_robin(_visible(found), REFERENCE_CAP)
    creators = resource_creators(
        {resource.created_by_id for group in picked for resource in group if resource.created_by_id is not None}
    )
    return [
        ResourceReference(
            type=kind.type,
            id=resource.url_id,
            name=resource.name or "Unnamed",
            url=kind.url(resource.url_id),
            created_at=resource.created_at,
            created_by=creators.get(resource.created_by_id) if resource.created_by_id is not None else None,
        )
        for kind, group in zip(_KINDS, picked)
        for resource in group
    ]
