"""The resources of other products that use an action, read through those products' facades."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence

from posthog.dataclasses import frozen
from posthog.resource_references.contracts import ReferencingResource, ResourceReference, ResourceReferenceType
from posthog.resource_references.creators import resource_creators
from posthog.resource_references.visibility import visible_to_viewer

from products.authorization.backend.facade.enums import ResourceType
from products.cdp.backend.facade import api as cdp_api
from products.cohorts.backend.facade import api as cohorts_api
from products.experiments.backend.facade.actions import (
    count_experiments_referencing_actions,
    experiments_referencing_action,
)
from products.product_analytics.backend.facade import api as product_analytics_api

# The most references one action lists, across every resource type.
REFERENCE_CAP = 50


@frozen
class _ReferenceKind:
    type: ResourceReferenceType
    access_type: ResourceType
    url: Callable[[str], str]


_INSIGHT = _ReferenceKind(
    type=ResourceReferenceType.INSIGHT, access_type=ResourceType.INSIGHT, url=lambda id: f"/insights/{id}"
)
_EXPERIMENT = _ReferenceKind(
    type=ResourceReferenceType.EXPERIMENT, access_type=ResourceType.EXPERIMENT, url=lambda id: f"/experiments/{id}"
)
_COHORT = _ReferenceKind(
    type=ResourceReferenceType.COHORT, access_type=ResourceType.COHORT, url=lambda id: f"/cohorts/{id}"
)
_HOG_FUNCTION = _ReferenceKind(
    type=ResourceReferenceType.HOG_FUNCTION, access_type=ResourceType.HOG_FUNCTION, url=lambda id: f"/functions/{id}"
)


def _search(*, team_id: int, project_id: int, action_id: int) -> list[tuple[_ReferenceKind, list[ReferencingResource]]]:
    """Insights, experiments, cohorts and hog functions that use the action, in that order, up to the cap of each."""
    insights = [
        ReferencingResource(
            id=str(insight.id),
            url_id=insight.short_id,
            team_id=team_id,
            name=insight.name or insight.derived_name,
            created_at=insight.created_at,
            created_by_id=insight.created_by_id,
        )
        for insight in product_analytics_api.insights_referencing_action(
            team_id=team_id, action_id=action_id, limit=REFERENCE_CAP
        )
    ]
    experiments = [
        ReferencingResource(
            id=str(experiment.id),
            url_id=str(experiment.id),
            team_id=team_id,
            name=experiment.name,
            created_at=experiment.created_at,
            created_by_id=experiment.created_by.id if experiment.created_by is not None else None,
        )
        for experiment in experiments_referencing_action(team_id, action_id, limit=REFERENCE_CAP)
    ]
    cohorts = [
        ReferencingResource(
            id=str(cohort.id),
            url_id=str(cohort.id),
            team_id=cohort.team_id,
            name=cohort.name,
            created_at=cohort.created_at,
            created_by_id=cohort.created_by_id,
        )
        for cohort in cohorts_api.cohorts_referencing_action(
            project_id=project_id, action_id=action_id, limit=REFERENCE_CAP
        )
    ]
    hog_functions = [
        ReferencingResource(
            id=str(hog_function.id),
            url_id=str(hog_function.id),
            team_id=team_id,
            name=hog_function.name,
            created_at=hog_function.created_at,
            created_by_id=hog_function.created_by_id,
        )
        for hog_function in cdp_api.hog_functions_referencing_action(
            team_id=team_id, action_id=action_id, limit=REFERENCE_CAP
        )
    ]
    return [(_INSIGHT, insights), (_EXPERIMENT, experiments), (_COHORT, cohorts), (_HOG_FUNCTION, hog_functions)]


def find(*, team_id: int, project_id: int, action_id: int) -> list[ResourceReference]:
    """The resources that use the action and that the request's user may view, insights first, 50 at most."""
    found = _search(team_id=team_id, project_id=project_id, action_id=action_id)
    visible = visible_to_viewer([(kind.access_type, resources) for kind, resources in found])
    # The cap applies after the access check, so resources the user cannot view do not take its places.
    picked = [(kind, resource) for (kind, _), resources in zip(found, visible) for resource in resources][
        :REFERENCE_CAP
    ]
    creators = resource_creators(
        {resource.created_by_id for _, resource in picked if resource.created_by_id is not None}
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
        for kind, resource in picked
    ]


def count(*, team_id: int, project_id: int, action_ids: Sequence[int]) -> dict[int, int]:
    if not action_ids:
        return {}
    counts: Counter[int] = Counter()
    counts.update(product_analytics_api.count_insights_referencing_actions(team_id=team_id, action_ids=action_ids))
    counts.update(count_experiments_referencing_actions(team_id, action_ids))
    counts.update(cohorts_api.count_cohorts_referencing_actions(project_id=project_id, action_ids=action_ids))
    counts.update(cdp_api.count_hog_functions_referencing_actions(team_id=team_id, action_ids=action_ids))
    return dict(counts)
