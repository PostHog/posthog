import json
from uuid import UUID

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.models import Organization, Team

from products.data_catalog.backend.logic.proposed_metrics_gate import (
    ComputeListUnavailable,
    compute_list,
    team_may_compute,
    teams_due_for_proposed_metrics,
)

LISTED = UUID("00000000-0000-0000-0000-00000000000a")

_MODULE = "products.data_catalog.backend.logic.proposed_metrics_gate"


_REMOTE_CONFIG = f"{_MODULE}.posthoganalytics.get_remote_config_payload"


class TestComputeGate(SimpleTestCase):
    @parameterized.expand(
        [
            ("listed", {"organization_ids": [str(LISTED)]}, frozenset({LISTED})),
            ("listed_as_json_text", json.dumps({"organization_ids": [str(LISTED)]}), frozenset({LISTED})),
            ("not_json", "organization_ids", None),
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
        with patch(_REMOTE_CONFIG, return_value=payload):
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
            patch(_REMOTE_CONFIG, side_effect=TimeoutError("flags timed out")),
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

        with patch(_REMOTE_CONFIG, return_value=payload):
            due = teams_due_for_proposed_metrics()

        assert due == [self.team.id]

    @parameterized.expand([("readable_list", True), ("unreadable_list", False)])
    def test_the_per_team_check_takes_only_an_existing_listed_team_with_consent(
        self, _name: str, readable_list: bool
    ) -> None:
        declined = Organization.objects.create(name="declined", is_ai_data_processing_approved=False)
        declined_team = Team.objects.create(organization=declined, name="declined project")
        unlisted_team = Team.objects.create(organization=Organization.objects.create(name="unlisted"), name="unlisted")
        deleted_team_id = unlisted_team.id + 1
        payload = {"organization_ids": [str(self.organization.id), str(declined.id)]} if readable_list else None

        with patch(_REMOTE_CONFIG, return_value=payload):
            allowed = [
                team_may_compute(team_id)
                for team_id in (self.team.id, declined_team.id, unlisted_team.id, deleted_team_id)
            ]

        assert allowed == [readable_list, False, False, False]
