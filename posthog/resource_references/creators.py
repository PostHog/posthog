from collections.abc import Collection

from posthog.constants import UserType
from posthog.models.user import User
from posthog.resource_references.contracts import ResourceCreator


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
