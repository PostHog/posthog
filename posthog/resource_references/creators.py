from collections.abc import Callable, Collection, Iterable

from posthog.constants import UserType
from posthog.models.user import User
from posthog.resource_references.contracts import (
    ReferencingResource,
    ResourceCreator,
    ResourceReference,
    ResourceReferenceType,
)


def resource_creators(user_ids: Collection[int]) -> dict[int, ResourceCreator]:
    """The creators of a list of references, keyed by user id, in one query."""
    if not user_ids:
        return {}
    return {
        user.id: ResourceCreator(
            type=UserType(user.type),
            id=user.id,
            uuid=user.uuid,
            distinct_id=user.distinct_id,
            first_name=user.first_name,
            last_name=user.last_name,
            email=user.email,
            is_email_verified=user.is_email_verified,
            hedgehog_config=user.hedgehog_config,
            role_at_organization=user.role_at_organization,
        )
        for user in User.objects.filter(id__in=list(user_ids))
    }


def references_with_creators(
    picked: Iterable[tuple[ResourceReferenceType, Callable[[str], str], ReferencingResource]],
) -> list[ResourceReference]:
    """Each picked resource in the shared response shape, in order, with every creator read in one query.

    A pick pairs the resource with its type and the function that builds its URL from its URL id.
    """
    picks = list(picked)
    creators = resource_creators(
        {resource.created_by_id for _, _, resource in picks if resource.created_by_id is not None}
    )
    return [
        ResourceReference(
            type=reference_type,
            id=resource.url_id,
            name=resource.name or "Unnamed",
            url=url(resource.url_id),
            created_at=resource.created_at,
            created_by=creators.get(resource.created_by_id) if resource.created_by_id is not None else None,
        )
        for reference_type, url, resource in picks
    ]
