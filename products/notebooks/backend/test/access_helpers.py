from posthog.test.base import APIBaseTest

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.models.access_control import AccessControl


def set_tracing_access(test: APIBaseTest, access_level: str) -> None:
    test.organization.available_product_features = [
        {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
    ]
    test.organization.save(update_fields=["available_product_features"])
    test.organization_membership.level = OrganizationMembership.Level.MEMBER
    test.organization_membership.save(update_fields=["level"])
    AccessControl.objects.create(team=test.team, resource="tracing", access_level=access_level)
