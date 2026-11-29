from datetime import UTC, datetime

from django.db import IntegrityError, transaction
from django.test import TestCase

from posthog.models.organization import Organization
from posthog.models.organization_entitlement_applied_state import OrganizationEntitlementAppliedState
from posthog.models.organization_entitlement_change import OrganizationEntitlementChange


class TestEntitlementAppliedState(TestCase):
    def test_uniqueness_is_per_organization_and_reactor(self) -> None:
        organizations = [Organization.objects.create(name=name) for name in ("First", "Second")]
        for organization in organizations:
            for reactor_key in ("exports", "other"):
                OrganizationEntitlementAppliedState.objects.create(
                    organization=organization,
                    reactor_key=reactor_key,
                    snapshot=[],
                    applied_at=datetime(2026, 11, 12, tzinfo=UTC),
                )
        with transaction.atomic(), self.assertRaises(IntegrityError):
            OrganizationEntitlementAppliedState.objects.create(
                organization=organizations[0],
                reactor_key="exports",
                snapshot=[],
                applied_at=datetime(2026, 11, 12, tzinfo=UTC),
            )
        for organization in organizations:
            assert OrganizationEntitlementAppliedState.objects.filter(organization=organization).count() == 2

    def test_change_version_is_unique_per_organization(self) -> None:
        organization, other_organization = (Organization.objects.create(name=name) for name in ("First", "Second"))
        OrganizationEntitlementChange.objects.create(organization=organization, version=1)
        OrganizationEntitlementChange.objects.create(organization=other_organization, version=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            OrganizationEntitlementChange.objects.create(organization=organization, version=1)
