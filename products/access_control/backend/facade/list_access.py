"""Which rows of a resource a list may show a user, for a caller that applies the decision in its own query."""

from typing import Optional

from posthog.models import Team, User
from posthog.scopes.catalog import APIScopeObject

from products.access_control.backend.facade.user_access_control import ListAccessFilter, UserAccessControl


def list_access_filter(
    *,
    user: User,
    team: Optional[Team],
    resource: APIScopeObject,
) -> Optional[ListAccessFilter]:
    """The rows of `resource` the user may list in `team`'s organization, or None when the list is not filtered.

    An organization admin gets None.
    """
    return UserAccessControl(user, team).list_access_filter(resource, include_all_if_admin=True)
