"""
Business logic for access_control.

Validation, calculations, business rules, ORM queries.
Called by facade/api.py.
"""

from uuid import UUID

from .models.access_control import AccessControl


def set_resource_access_rule(
    *, team_id: int, resource: str, access_level: str, organization_member_id: UUID | None
) -> None:
    AccessControl.objects.update_or_create(
        team_id=team_id,
        resource=resource,
        resource_id=None,
        organization_member_id=organization_member_id,
        role_id=None,
        defaults={"access_level": access_level},
    )
