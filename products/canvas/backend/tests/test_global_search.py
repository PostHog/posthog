from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.models import Team

from products.canvas.backend.facade import testing as canvas_testing
from products.canvas.backend.facade.contracts import CanvasViewer
from products.canvas.backend.facade.search import search_canvases
from products.tasks.backend.facade import testing as tasks_testing


class TestCanvasGlobalSearch(BaseTest):
    @parameterized.expand([("own project", True), ("another project", False)])
    def test_searches_only_when_the_project_matches_the_viewer(self, _name: str, own_project: bool) -> None:
        channel = tasks_testing.create_channel(team_id=self.team.id, name="shared", created_by_id=self.user.id)
        canvas_id = canvas_testing.create_canvas(
            team_id=self.team.id, channel_id=channel, name="Revenue board", created_by_id=self.user.id
        )
        project_id = self.team.project_id if own_project else Team.objects.create(organization=self.organization).id

        found = search_canvases(
            project_id=project_id,
            viewer=CanvasViewer(team_id=self.team.id, user_id=self.user.id, sandboxed=False, sandbox_task_id=None),
            query="revenue",
            limit=10,
            include_count=True,
        )

        assert [hit.id for hit in found.hits] == ([canvas_id] if own_project else [])
        assert found.total_count == (1 if own_project else 0)
