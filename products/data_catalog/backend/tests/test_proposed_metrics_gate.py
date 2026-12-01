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
    team_may_compute,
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
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_a_malformed_list_takes_no_organization(
        self, _name: str, payload: object, expected: frozenset[UUID] | None
    ) -> None:
        with patch(f"{_MODULE}.posthoganalytics.evaluate_flags", return_value=_flags(payload)):
            if expected is None:
                with self.assertRaises(ComputeListUnavailable):
                    compute_list()
            else:
                assert compute_list() == expected

    @parameterized.expand([("cloud", "US", ComputeListUnavailable), ("self_hosted", None, None)])
    @override_settings(DEBUG=False)
    def test_a_failed_flag_read_takes_no_organization_and_raises_only_on_cloud(
        self, _name: str, cloud_deployment: str | None, error: type[Exception] | None
    ) -> None:
        with (
            self.settings(CLOUD_DEPLOYMENT=cloud_deployment),
            patch(f"{_MODULE}.posthoganalytics.evaluate_flags", side_effect=TimeoutError("flags timed out")),
        ):
            if error is None:
                assert compute_list() == frozenset()
            else:
                with self.assertRaises(error):
                    compute_list()


@override_settings(CLOUD_DEPLOYMENT="US")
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

    def test_the_per_team_check_takes_a_team_with_consent_and_skips_a_deleted_team(self) -> None:
        deleted_team_id = Team.objects.order_by("-id").values_list("id", flat=True)[0] + 1

        assert (team_may_compute(self.team.id), team_may_compute(deleted_team_id)) == (True, False)
