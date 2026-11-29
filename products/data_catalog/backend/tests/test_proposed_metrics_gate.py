from types import SimpleNamespace
from uuid import UUID

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.models import Organization, Team

from products.data_catalog.backend.logic.proposed_metrics_gate import (
    ComputeListUnavailable,
    OrganizationConsent,
    compute_list,
    eligible_organization_ids,
    teams_due_for_proposed_metrics,
)

LISTED = UUID("00000000-0000-0000-0000-00000000000a")
UNLISTED = UUID("00000000-0000-0000-0000-00000000000b")

_MODULE = "products.data_catalog.backend.logic.proposed_metrics_gate"


def _flags(payload: object) -> SimpleNamespace:
    return SimpleNamespace(get_flag_payload=lambda _key: payload)


class TestComputeGate(SimpleTestCase):
    @parameterized.expand(
        [
            ("listed_approved_no_baa", LISTED, True, False, True),
            ("signed_baa", LISTED, True, True, False),
            ("ai_processing_not_approved", LISTED, False, False, False),
            ("not_on_the_list", UNLISTED, True, False, False),
        ]
    )
    def test_eligible_organizations(
        self, _name: str, organization_id: UUID, approved: bool, signed_baa: bool, eligible: bool
    ) -> None:
        consent = OrganizationConsent(
            organization_id=organization_id, ai_data_processing_approved=approved, signed_baa=signed_baa
        )

        assert eligible_organization_ids([consent], frozenset({LISTED})) == (
            frozenset({organization_id}) if eligible else frozenset()
        )

    @parameterized.expand(
        [
            ("listed", {"organization_ids": [str(LISTED)]}, frozenset({LISTED})),
            ("empty_list_stops_every_run", {"organization_ids": []}, frozenset()),
            ("no_payload", None, None),
            ("not_an_object", [str(LISTED)], None),
            ("ids_not_a_list", {"organization_ids": str(LISTED)}, None),
            ("id_not_a_uuid", {"organization_ids": [str(LISTED), "org-7"]}, None),
        ]
    )
    @override_settings(DEBUG=False)
    def test_a_malformed_list_takes_no_organization(
        self, _name: str, payload: object, expected: frozenset[UUID] | None
    ) -> None:
        with patch(f"{_MODULE}.posthoganalytics.evaluate_flags", return_value=_flags(payload)):
            if expected is None:
                with self.assertRaises(ComputeListUnavailable):
                    compute_list()
            else:
                assert compute_list() == expected

    @override_settings(DEBUG=False)
    def test_a_failed_flag_read_takes_no_organization(self) -> None:
        with patch(f"{_MODULE}.posthoganalytics.evaluate_flags", side_effect=TimeoutError("flags timed out")):
            with self.assertRaises(ComputeListUnavailable):
                compute_list()


class TestTeamsDue(BaseTest):
    def test_takes_the_project_teams_of_listed_organizations_that_approved_ai(self) -> None:
        Team.objects.create(organization=self.organization, name="child environment", parent_team=self.team)
        declined = Organization.objects.create(name="declined", is_ai_data_processing_approved=False)
        Team.objects.create(organization=declined, name="declined project")
        unlisted = Organization.objects.create(name="unlisted")
        Team.objects.create(organization=unlisted, name="unlisted project")
        payload = {"organization_ids": [str(self.organization.id), str(declined.id)]}

        with patch(f"{_MODULE}.posthoganalytics.evaluate_flags", return_value=_flags(payload)):
            due = teams_due_for_proposed_metrics()

        assert due == [self.team.id]
