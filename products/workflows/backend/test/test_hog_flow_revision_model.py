from posthog.test.base import BaseTest

from posthog.models.organization import Organization
from posthog.models.scoping import team_scope
from posthog.models.team.team import Team

from products.workflows.backend.models import HogFlow, HogFlowRevision


class TestHogFlowRevisionModel(BaseTest):
    def test_save_derives_team_from_workflow(self):
        other_org = Organization.objects.create(name="other")
        other_team = Team.objects.create(organization=other_org, name="other team")
        flow = HogFlow.objects.create(team=self.team, name="Flow")

        with team_scope(other_team.id):
            revision = HogFlowRevision.objects.create(team=other_team, hog_flow=flow, version=1, content={})

        assert revision.team_id == self.team.id
        with team_scope(self.team.id):
            assert HogFlowRevision.objects.filter(hog_flow=flow).count() == 1
        with team_scope(other_team.id):
            assert HogFlowRevision.objects.count() == 0
