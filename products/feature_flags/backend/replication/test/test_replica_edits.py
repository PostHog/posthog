from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team

from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink


def _condition(key: str, value: Any, rollout: int | None = 100) -> dict[str, Any]:
    return {
        "properties": [{"key": key, "type": "person", "value": value, "operator": "exact"}],
        "rollout_percentage": rollout,
    }


EMAIL = _condition("email", "a@example.com")


class TestReplicaEdits(APIBaseTest):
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
        self._patch(self.source, {"replicate_to": [self.production.id]})
        self.replica = FeatureFlag.objects.get(team=self.production, key="checkout")

    def _patch(self, flag: FeatureFlag, data: dict[str, Any]) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(f"/api/projects/{flag.team_id}/feature_flags/{flag.id}/", data, format="json")

    def _row(self) -> FeatureFlagReplica:
        return FeatureFlagReplica.objects.unscoped().get()

    @parameterized.expand(
        [
            ("on and off", {"active": True}, ["conditions", "payloads"]),
            ("rollout", {"filters": {"groups": [{**EMAIL, "rollout_percentage": 40}]}}, ["conditions", "payloads"]),
            ("payloads left out", {"filters": {"groups": [EMAIL], "payloads": {"true": '"own"'}}}, ["conditions"]),
        ]
    )
    def test_per_project_edits_keep_the_replica_attached(self, _name: str, data: dict, parts: list[str]) -> None:
        FeatureFlagReplica.objects.unscoped().update(replicated_parts=parts)

        response = self._patch(self.replica, data)

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.replica.refresh_from_db()
        assert self.replica.replica_of_id == self.source.id
        assert self._row().status == "synced"

    def test_editing_replicated_fields_needs_stop_replication_and_then_detaches(self) -> None:
        edit = {"filters": {"groups": [_condition("email", "b@example.com", rollout=0)]}}

        refused = self._patch(self.replica, edit)
        accepted = self._patch(self.replica, {**edit, "stop_replication": True})
        self._patch(self.source, {"name": "Later change"})

        assert refused.status_code == status.HTTP_409_CONFLICT
        assert refused.json()["code"] == "replica_edit_stops_replication"
        assert "`checkout` in" in refused.json()["detail"]
        assert accepted.status_code == status.HTTP_200_OK, accepted.json()
        self.replica.refresh_from_db()
        assert self.replica.replica_of_id is None
        assert self.replica.name != "Later change"
        row = self._row()
        assert (row.status, row.detached_by_id) == ("detached", self.user.id)
        source = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/").json()
        assert source["replication"][0]["detached_by"] == (self.user.first_name or self.user.email)
        for flag_id in (self.source.id, self.replica.id):
            assert ActivityLog.objects.filter(
                item_id=str(flag_id), detail__trigger__job_type="feature_flag_replication_stopped"
            ).exists()

    def test_replicate_again_overwrites_the_detached_replica(self) -> None:
        self._patch(self.replica, {"name": "Edited in production", "stop_replication": True})

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replicate_again/",
                {"project_id": self.production.id},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.replica.refresh_from_db()
        assert self.replica.replica_of_id == self.source.id
        assert self.replica.name == self.source.name
        assert self._row().status == "synced"

    @parameterized.expand([("refused", False), ("confirmed", True)])
    def test_copy_over_a_replica(self, _name: str, stop_replication: bool) -> None:
        other = Team.objects.create(organization=self.organization, name="Other")
        FeatureFlag.objects.create(team=other, key="checkout", filters={"groups": [_condition("plan", "pro")]})

        response = self.client.post(
            f"/api/organizations/{self.organization.id}/feature_flags/copy_flags",
            {
                "feature_flag_key": "checkout",
                "from_project": other.id,
                "target_project_ids": [self.production.id],
                "stop_replication": stop_replication,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert bool(response.json()["success"]) is stop_replication
        self.replica.refresh_from_db()
        assert (self.replica.replica_of_id is None) is stop_replication

    def test_scheduled_change_on_a_replica_detaches_it_when_it_runs(self) -> None:
        self.replica.scheduled_changes_dispatcher(
            {"operation": "add_release_condition", "value": {"groups": [_condition("plan", "pro")]}}, user=self.user
        )

        self.replica.refresh_from_db()
        assert self.replica.replica_of_id is None
        assert self._row().status == "detached"

    def test_replica_attached_again_asks_before_an_edit_until_its_sync_runs(self) -> None:
        self._patch(self.replica, {"name": "Edited in production", "stop_replication": True})
        # The sync after "Replicate again" hasn't run yet, so the replica has no condition IDs.
        self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replicate_again/",
            {"project_id": self.production.id},
            format="json",
        )

        rollout_only = self.client.patch(
            f"/api/projects/{self.production.id}/feature_flags/{self.replica.id}/",
            {"filters": {"groups": [{**EMAIL, "rollout_percentage": 30}]}},
            format="json",
        )
        rename = self.client.patch(
            f"/api/projects/{self.production.id}/feature_flags/{self.replica.id}/", {"name": "Again"}, format="json"
        )

        assert rollout_only.status_code == status.HTTP_200_OK, rollout_only.json()
        assert rename.status_code == status.HTTP_409_CONFLICT

    def test_replicate_again_refuses_a_project_that_no_longer_receives(self) -> None:
        self._patch(self.replica, {"name": "Edited in production", "stop_replication": True})
        FeatureFlagReplicationLink.objects.unscoped().all().delete()

        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replicate_again/",
            {"project_id": self.production.id},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        self.replica.refresh_from_db()
        assert self.replica.replica_of_id is None
