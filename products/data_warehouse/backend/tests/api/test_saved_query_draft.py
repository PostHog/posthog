import uuid

from posthog.test.base import APIBaseTest

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team

from products.access_control.backend.facade.testing import create_access_control
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery, DataWarehouseSavedQueryDraft


class TestDataWarehouseSavedQueryDraft(APIBaseTest):
    def test_create_draft(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as event from events LIMIT 100",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        draft = response.json()
        self.assertEqual(
            draft["query"],
            {
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
        )
        # no attached view
        self.assertEqual(draft["name"], "Untitled")

    def test_update_draft(self):
        draft = DataWarehouseSavedQueryDraft.objects.create(
            team=self.team,
            created_by=self.user,
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/{draft.id}/",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as updated from events LIMIT 100",
                },
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        draft.refresh_from_db()
        self.assertEqual(
            draft.query,
            {
                "kind": "HogQLQuery",
                "query": "select event as updated from events LIMIT 100",
            },
        )
        # no attached view
        self.assertEqual(draft.name, None)

    def test_delete_draft(self):
        draft = DataWarehouseSavedQueryDraft.objects.create(
            team=self.team,
            created_by=self.user,
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            name="test_draft",
        )

        response = self.client.delete(
            f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/{draft.id}/",
        )

        self.assertEqual(response.status_code, 204, response.content)
        self.assertFalse(DataWarehouseSavedQueryDraft.objects.filter(id=draft.id).exists())

    def test_list_drafts(self):
        team2 = Team.objects.create(organization=self.organization)

        draft = DataWarehouseSavedQueryDraft.objects.create(
            team=self.team,
            created_by=self.user,
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            name="test_draft",
        )

        DataWarehouseSavedQueryDraft.objects.create(
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            name="test_draft_2",
        )
        DataWarehouseSavedQueryDraft.objects.create(
            team=team2,
            created_by=self.user,
            query={
                "kind": "HogQLQuery",
                "query": "select event as event from events LIMIT 100",
            },
            name="test_draft_2",
        )
        response = self.client.get(f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/")

        self.assertEqual(response.status_code, 200, response.content)
        response_data = response.json()

        # Verify pagination metadata
        self.assertIn("count", response_data)
        self.assertIn("next", response_data)
        self.assertIn("previous", response_data)
        self.assertIn("results", response_data)

        # Verify content
        self.assertEqual(response_data["count"], 1)
        self.assertIsNone(response_data["next"])
        self.assertIsNone(response_data["previous"])
        self.assertEqual(len(response_data["results"]), 1)
        self.assertEqual(response_data["results"][0]["id"], str(draft.id))
        self.assertEqual(response_data["results"][0]["name"], "test_draft")

    def test_create_draft_with_saved_query_id(self):
        # Create a saved query first
        saved_query = DataWarehouseSavedQuery.objects.create(
            name="test_query",
            team=self.team,
            query={
                "kind": "HogQLQuery",
                "query": "select event from events LIMIT 50",
            },
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/",
            {
                "query": {
                    "kind": "HogQLQuery",
                    "query": "select event as updated_event from events LIMIT 100",
                },
                "saved_query_id": str(saved_query.id),
            },
        )

        self.assertEqual(response.status_code, 201, response.content)
        draft = response.json()
        self.assertEqual(draft["saved_query_id"], str(saved_query.id))
        self.assertEqual(draft["name"], "(1) test_query")
        # Verify it was actually saved to the database
        draft_obj = DataWarehouseSavedQueryDraft.objects.get(id=draft["id"])
        self.assertIsNotNone(draft_obj.saved_query)
        assert draft_obj.saved_query is not None
        self.assertEqual(draft_obj.saved_query.id, saved_query.id)

    @parameterized.expand(
        [
            ("create", "other_team"),
            ("create", "nonexistent"),
            ("create", "access_denied"),
            ("create", "deleted"),
            ("update", "other_team"),
            ("update", "nonexistent"),
            ("update", "access_denied"),
            ("update", "deleted"),
        ]
    )
    def test_rejects_saved_query_id_outside_team(self, method: str, id_kind: str):
        other_org = Organization.objects.create(name="Other org")
        other_team = Team.objects.create(organization=other_org, name="Other team")
        foreign_saved_query = DataWarehouseSavedQuery.objects.create(
            name="confidential_query",
            team=other_team,
            query={"kind": "HogQLQuery", "query": "select 1"},
        )
        denied_saved_query = DataWarehouseSavedQuery.objects.create(
            name="confidential_query",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "select 1"},
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        create_access_control(
            team_id=self.team.id,
            resource="warehouse_view",
            resource_id=str(denied_saved_query.id),
            access_level="none",
            organization_member_id=OrganizationMembership.objects.get(
                user=self.user, organization=self.organization
            ).id,
        )
        deleted_saved_query = DataWarehouseSavedQuery.objects.create(
            name="deleted_confidential_query",
            team=self.team,
            query={"kind": "HogQLQuery", "query": "select 1"},
            deleted=True,
        )
        saved_query_id = {
            "other_team": str(foreign_saved_query.id),
            "access_denied": str(denied_saved_query.id),
            "deleted": str(deleted_saved_query.id),
        }.get(id_kind, str(uuid.uuid4()))
        body = {"query": {"kind": "HogQLQuery", "query": "select 2"}, "saved_query_id": saved_query_id}

        if method == "create":
            response = self.client.post(f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/", body)
        else:
            draft = DataWarehouseSavedQueryDraft.objects.create(team=self.team, created_by=self.user, query={})
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/warehouse_saved_query_drafts/{draft.id}/", body
            )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["attr"], "saved_query_id")
        self.assertNotIn("confidential_query", response.content.decode())
        self.assertFalse(DataWarehouseSavedQueryDraft.objects.filter(saved_query_id=saved_query_id).exists())
