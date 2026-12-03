"""Test-support facade for access_control.

Test suites outside the product plant roles, role members, access control rows and property
access control rows. They get
them here instead of importing the models.
"""

from typing import Literal
from uuid import UUID

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, Team

from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.models.role import Role, RoleMembership
from products.event_definitions.backend.facade.testing import create_property_definition
from products.event_definitions.backend.models import PropertyDefinition


def create_role(*, organization_id: UUID, name: str) -> UUID:
    return Role.objects.create(organization_id=organization_id, name=name).id


def add_role_member(*, role_id: UUID, user_id: int) -> UUID:
    """Put one user in the role.

    The row carries no organization member, which is the shape `valid_for_authorization`
    always keeps. A test that needs the other shape names the membership.
    """
    return RoleMembership.objects.create(role_id=role_id, user_id=user_id).id


def create_access_control(
    *,
    team_id: int,
    resource: str,
    access_level: str,
    resource_id: str | None = None,
    organization_member_id: UUID | None = None,
    role_id: UUID | None = None,
) -> UUID:
    """One access control row, as stored.

    `set_object_access_control` is the production door, and it always needs a subject. A row
    with no member and no role sets the level everyone starts from, which only a fixture writes
    directly.
    """
    return AccessControl.objects.create(
        team_id=team_id,
        resource=resource,
        resource_id=resource_id,
        access_level=access_level,
        organization_member_id=organization_member_id,
        role_id=role_id,
    ).id


def delete_access_control(*, team_id: int, access_control_id: UUID) -> None:
    """Delete one access control row, signals and all, as the production delete does."""
    AccessControl.objects.get(id=access_control_id, team_id=team_id).delete()


def remove_role_member(*, organization_id: UUID, role_membership_id: UUID) -> None:
    RoleMembership.objects.get(id=role_membership_id, role__organization_id=organization_id).delete()


def create_property_access_control(
    *,
    team_id: int,
    property_definition_id: UUID,
    access_level: str,
    organization_member_id: UUID | None = None,
    role_id: UUID | None = None,
) -> UUID:
    return PropertyAccessControl.objects.create(
        team_id=team_id,
        property_definition_id=property_definition_id,
        access_level=access_level,
        organization_member_id=organization_member_id,
        role_id=role_id,
    ).id


def delete_property_access_control_rule(*, team_id: int, property_access_control_id: UUID) -> None:
    PropertyAccessControl.objects.get(id=property_access_control_id, team_id=team_id).delete()


PropertyAccess = Literal["restricted", "granted", "admin"]


def _enable_property_rules(team: Team, membership: OrganizationMembership, *, admin: bool = False) -> None:
    organization = team.organization
    features = {feature["key"] for feature in organization.available_product_features or []}
    if AvailableFeature.PROPERTY_ACCESS_CONTROL not in features:
        organization.available_product_features = [
            *(organization.available_product_features or []),
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL},
        ]
        organization.save()
    membership.level = OrganizationMembership.Level.ADMIN if admin else OrganizationMembership.Level.MEMBER
    membership.save()


def set_member_property_access(*, team: Team, membership: OrganizationMembership, access: PropertyAccess) -> None:
    """Hide one event property from members of the team, then give `membership` the named access.

    "restricted" leaves the member under the rule, "granted" gives the member read access back,
    and "admin" makes the member an organization admin, whom property rules never restrict.
    """
    _enable_property_rules(team, membership, admin=access == "admin")
    definition = PropertyDefinition.objects.create(team=team, name="private_note", type=PropertyDefinition.Type.EVENT)
    PropertyAccessControl.objects.create(team=team, property_definition=definition, access_level="none")
    if access == "granted":
        PropertyAccessControl.objects.create(
            team=team, property_definition=definition, organization_member=membership, access_level="read"
        )


def hide_event_property_from_member(*, team: Team, membership: OrganizationMembership, name: str) -> None:
    """Hide one event property from `membership` alone, as a plain member. The team's own rules leave it visible."""
    _enable_property_rules(team, membership)
    definition = create_property_definition(team_id=team.id, name=name)
    PropertyAccessControl.objects.create(
        team=team, property_definition_id=definition.id, organization_member=membership, access_level="none"
    )
