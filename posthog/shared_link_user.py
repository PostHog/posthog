"""Lives outside posthog.auth so the hogql layer can import it without a circular import."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ObjectDoesNotExist

if TYPE_CHECKING:
    from posthog.models.sharing_configuration import SharingConfiguration
    from posthog.models.user import User


class SharedLinkUser(AnonymousUser):
    """Anonymous viewer of a publicly shared dashboard/insight/notebook"""

    # Django's AnonymousUser has no email; query modifiers read user.email for internal-user tagging.
    email: str | None = None

    def __init__(self, sharing_configuration: SharingConfiguration):
        if not sharing_configuration.enabled:
            raise ValueError("SharedLinkUser requires an enabled sharing configuration")
        super().__init__()
        self.sharing_configuration = sharing_configuration
        # Read by query analytics tagging (QueryRunner.run) and modifier resolution.
        self.distinct_id = f"shared-viewer-{sharing_configuration.team_id}"

    def creator(self) -> User | None:
        """The person who shared the link: `shared_by`, otherwise the dashboard or insight creator."""
        try:
            # shared_by has no database constraint, so it can point at a deleted user.
            shared_by = self.sharing_configuration.shared_by
        except ObjectDoesNotExist:
            shared_by = None
        if shared_by is not None:
            return shared_by
        for resource in (self.sharing_configuration.dashboard, self.sharing_configuration.insight):
            if resource is not None and resource.created_by is not None:
                return resource.created_by
        return None

    def readable_system_table_access_scopes(self) -> set[str]:
        """No RBAC identity - no access-controlled system tables (read by Database.create_for)."""
        return set()
