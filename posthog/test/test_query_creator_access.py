from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, Team
from posthog.query_creator_access import assert_creator_can_run, creator_access_revoked, insight_ids_creator_cannot_view

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.facade import api as dashboards_api
from products.dashboards.backend.facade.testing import create_dashboard
from products.product_analytics.backend.facade.models import Insight


class TestCreatorAccessRevoked(BaseTest):
    def test_current_member_is_not_revoked(self) -> None:
        assert creator_access_revoked(self.user, self.team) is False

    def test_none_owner_is_revoked(self) -> None:
        assert creator_access_revoked(None, self.team) is True

    def test_deactivated_owner_is_revoked(self) -> None:
        self.user.is_active = False
        self.user.save()
        assert creator_access_revoked(self.user, self.team) is True

    def test_owner_removed_from_org_is_revoked(self) -> None:
        OrganizationMembership.objects.filter(organization=self.organization, user=self.user).delete()
        assert creator_access_revoked(self.user, self.team) is True

    def test_member_without_project_access_lost_access_rather_than_left(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        # Admins keep access to a private project, so the owner is demoted to a plain member first.
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="none"
        )
        # Still in the org, so not "left": the recipients' message must say access, not membership.
        assert creator_access_revoked(self.user, self.team) is False
        with self.assertRaises(UserAccessControlError) as raised:
            assert_creator_can_run(self.user, self.team)
        assert raised.exception.resource == "project"

    @parameterized.expand([("project_team", False), ("environment", True)])
    def test_a_dashboard_ref_is_checked_with_the_rules_of_the_dashboard_team(
        self, _name: str, via_environment: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        open_id = create_dashboard(team_id=self.team.id)
        restricted_id = create_dashboard(team_id=self.team.id)
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(restricted_id), access_level="none"
        )
        open_dashboard = dashboards_api.get_dashboard(team_id=self.team.id, dashboard_id=open_id)
        restricted_dashboard = dashboards_api.get_dashboard(team_id=self.team.id, dashboard_id=restricted_id)
        assert open_dashboard is not None and restricted_dashboard is not None
        team = (
            Team.objects.create(organization=self.organization, parent_team=self.team) if via_environment else self.team
        )

        assert_creator_can_run(self.user, team, open_dashboard.access_ref)
        with self.assertRaises(UserAccessControlError) as raised:
            assert_creator_can_run(self.user, team, restricted_dashboard.access_ref)
        assert (raised.exception.resource, raised.exception.resource_id) == ("dashboard", str(restricted_id))

    @parameterized.expand(
        [
            ("main_team_private", True, False, False),
            ("environment_private", True, True, True),
            ("tile_from_a_private_environment", False, True, True),
        ]
    )
    def test_tile_access_follows_the_environments_of_the_job_and_the_tile(
        self, _name: str, job_in_environment: bool, environment_is_private: bool, hidden: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        environment = Team.objects.create(organization=self.organization, project=self.project)
        private_team = environment if environment_is_private else self.team
        AccessControl.objects.create(
            team=private_team, resource="project", resource_id=str(private_team.id), access_level="none"
        )
        insight = Insight.objects.create(team=environment, name="Tile")
        job_team = environment if job_in_environment else self.team

        assert insight_ids_creator_cannot_view(self.user, job_team, [insight]) == ({insight.pk} if hidden else set())
