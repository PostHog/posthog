from datetime import UTC, datetime

from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import OrganizationDomain, OrganizationMembership, User

from products.access_control.backend.facade.testing import create_access_control
from products.workflows.backend.models import HogFlow
from products.workflows.backend.services.workflow_viewers import users_who_can_view_workflow, workflows_user_can_view


class TestWorkflowViewers(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.member = User.objects.create_and_join(
            self.organization, "member@example.com", "password", level=OrganizationMembership.Level.MEMBER
        )
        self.membership_id = OrganizationMembership.objects.get(user=self.member).id
        self.flow = HogFlow.objects.create(team=self.team, name="Welcome", actions=[], created_by=self.user)
        self.other = HogFlow.objects.create(team=self.team, name="Nurture", actions=[], created_by=self.user)

    @parameterized.expand(
        [
            ("allowed", {"flow", "other"}),
            ("denied_workflows", set()),
            ("denied_project", set()),
            ("denied_this_workflow", {"other"}),
            ("granted_only_this_workflow", {"flow"}),
            ("creator_of_one_workflow_in_a_closed_project", set()),
            ("outside_the_verified_domains", set()),
        ]
    )
    def test_the_batched_check_agrees_with_the_single_check(self, case: str, visible: set[str]) -> None:
        member = self.membership_id
        if case == "denied_workflows":
            create_access_control(
                team_id=self.team.id, resource="hog_flow", access_level="none", organization_member_id=member
            )
        elif case == "denied_project":
            create_access_control(
                team_id=self.team.id, resource="project", resource_id=str(self.team.id), access_level="none"
            )
        elif case == "denied_this_workflow":
            create_access_control(
                team_id=self.team.id,
                resource="hog_flow",
                resource_id=str(self.flow.id),
                access_level="none",
                organization_member_id=member,
            )
        elif case == "granted_only_this_workflow":
            create_access_control(team_id=self.team.id, resource="hog_flow", access_level="none")
            create_access_control(
                team_id=self.team.id,
                resource="hog_flow",
                resource_id=str(self.flow.id),
                access_level="viewer",
                organization_member_id=member,
            )
        elif case == "creator_of_one_workflow_in_a_closed_project":
            create_access_control(team_id=self.team.id, resource="hog_flow", access_level="none")
            HogFlow.objects.filter(id=self.other.id).update(created_by=self.member)
            self.other.refresh_from_db()
        elif case == "outside_the_verified_domains":
            OrganizationDomain.objects.create(
                organization=self.organization, domain="example.org", verified_at=datetime(2026, 12, 1, tzinfo=UTC)
            )
            self.organization.enforce_verified_domains = True
            self.organization.save()

        workflows = [(str(flow.id), flow.created_by_id) for flow in (self.flow, self.other)]
        single = {
            workflow_id
            for workflow_id, created_by_id in workflows
            if users_who_can_view_workflow(self.team, workflow_id, created_by_id, [self.member])
        }

        assert single == {str(getattr(self, name).id) for name in visible}
        assert workflows_user_can_view(self.team, self.member, workflows) == single
