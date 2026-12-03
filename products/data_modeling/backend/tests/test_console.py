from posthog.test.base import BaseTest

from products.data_modeling.backend.models.dag import DAG
from products.data_modeling.backend.models.datawarehouse_saved_query import DataWarehouseSavedQuery
from products.data_modeling.backend.models.node import Node, NodeType

TOOL_PATH = "/admin/console/tools/materialization-eligibility/"


class TestMaterializationEligibilityTool(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_staff = True
        self.user.save()
        self.client.force_login(self.user)
        dag = DAG.objects.create(team=self.team, name=f"posthog_{self.team.id}")
        self.view = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="daily_counts",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
            },
        )
        Node.objects.create(team=self.team, dag=dag, name="daily_counts", saved_query=self.view, type=NodeType.VIEW)

    def _project_path(self) -> str:
        return f"/admin/console/projects/{self.team.pk}/tools/materialization-eligibility/"

    def test_staff_see_each_view_with_both_modes(self) -> None:
        response = self.client.get(self._project_path(), {"saved_query_ids": str(self.view.id)})

        assert response.status_code == 200
        content = response.content.decode()
        assert "daily_counts" in content
        assert "Not fully checked" in content
        assert "Next step: Materialize it. It can refresh" in content
        assert "match no view" not in content

    def test_a_project_id_opens_the_page_under_that_project(self) -> None:
        response = self.client.get(TOOL_PATH, {"team": str(self.team.pk), "saved_query_ids": str(self.view.id)})

        assert response.status_code == 307
        assert response["Location"] == f"{self._project_path()}?saved_query_ids={self.view.id}"

    def test_bad_ids_show_the_form_error_and_no_table(self) -> None:
        response = self.client.get(self._project_path(), {"saved_query_ids": "not-a-uuid"})

        content = response.content.decode()
        assert "Enter valid comma-separated UUIDs." in content
        assert "daily_counts" not in content

    def test_non_staff_are_sent_to_the_admin_login(self) -> None:
        self.user.is_staff = False
        self.user.save()

        response = self.client.get(self._project_path())

        assert response.status_code == 302
        assert "/admin/login/" in response["Location"]
