from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from rest_framework import status

from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink

EMAIL = {
    "properties": [{"key": "email", "type": "person", "value": "a@example.com", "operator": "exact"}],
    "rollout_percentage": 100,
}


class TestReplicationDeletes(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        enabled = patch("products.feature_flags.backend.replication.links.feature_enabled_or_false", return_value=True)
        enabled.start()
        self.addCleanup(enabled.stop)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.production = Team.objects.create(organization=self.organization, name="Production")
        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)
        self.source = FeatureFlag.objects.create(
            team=self.team, key="checkout", created_by=self.user, filters={"groups": [EMAIL]}
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/",
                {"replicate_to": [self.production.id]},
                format="json",
            )
        self.replica = FeatureFlag.objects.get(team=self.production, key="checkout")

    def test_batched_delete_of_a_source_turns_its_replicas_into_normal_flags(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/bulk_delete/", {"ids": [self.source.id]}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.replica.refresh_from_db()
        assert (self.replica.deleted, self.replica.replica_of_id) == (False, None)
        assert not FeatureFlagReplica.objects.unscoped().exists()

    def test_deleting_a_replica_removes_its_project_without_stop_replication(self) -> None:
        response = self.client.patch(
            f"/api/projects/{self.production.id}/feature_flags/{self.replica.id}/", {"deleted": True}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not FeatureFlagReplica.objects.unscoped().exists()
        self.source.refresh_from_db()
        assert self.source.condition_ids is None

    def test_deleting_a_source_with_its_replicas_in_one_request(self) -> None:
        response: Any = self.client.post(
            f"/api/organizations/{self.organization.id}/feature_flags/delete_in_projects",
            {"feature_flag_key": "checkout", "project_ids": [self.team.id, self.production.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert {item["project_id"] for item in response.json()["deleted"]} == {self.team.id, self.production.id}
        assert not FeatureFlag.objects.filter(key="checkout").exists()
        assert not FeatureFlagReplica.objects.unscoped().exists()

    def test_deleting_a_detached_replica_removes_its_row(self) -> None:
        self.client.patch(
            f"/api/projects/{self.production.id}/feature_flags/{self.replica.id}/",
            {"name": "Edited in production", "stop_replication": True},
            format="json",
        )

        self.client.patch(
            f"/api/projects/{self.production.id}/feature_flags/{self.replica.id}/", {"deleted": True}, format="json"
        )

        assert not FeatureFlagReplica.objects.unscoped().exists()
