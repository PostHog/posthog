from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team

from products.cohorts.backend.models.cohort import Cohort
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink


def _condition(key: str, value: Any, rollout: int | None = 100) -> dict[str, Any]:
    return {
        "properties": [{"key": key, "type": "person", "value": value, "operator": "exact"}],
        "rollout_percentage": rollout,
    }


EMAIL = _condition("email", "a@example.com")
COUNTRY = _condition("country", "BR")


@patch("products.feature_flags.backend.replication.links.feature_enabled_or_false", return_value=True)
class TestFlagReplication(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.production = Team.objects.create(organization=self.organization, name="Production")
        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)
        self.source = FeatureFlag.objects.create(
            team=self.team, key="checkout", name="Checkout", created_by=self.user, filters={"groups": [EMAIL]}
        )

    def _patch(self, flag: FeatureFlag, data: dict[str, Any]) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.patch(f"/api/projects/{flag.team_id}/feature_flags/{flag.id}/", data, format="json")

    def _replica(self) -> FeatureFlag:
        return FeatureFlag.objects.get(team=self.production, key="checkout")

    def test_adding_a_project_creates_the_replica_off_and_at_zero(self, _enabled: Any) -> None:
        response = self._patch(self.source, {"replicate_to": [self.production.id]})

        assert response.status_code == status.HTTP_200_OK, response.json()
        replica = self._replica()
        assert replica.active is False
        assert replica.replica_of_id == self.source.id
        assert [group["rollout_percentage"] for group in replica.filters["groups"]] == [0]
        assert FeatureFlagReplica.objects.unscoped().get().status == "synced"

    def test_source_edits_keep_each_replica_rollout(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        replica = self._replica()
        replica.filters = {**replica.filters, "groups": [{**replica.filters["groups"][0], "rollout_percentage": 25}]}
        replica.active = True
        replica.save()

        edited_email = _condition("email", "b@example.com", rollout=100)
        response = self._patch(self.source, {"filters": {"groups": [edited_email, COUNTRY]}})

        assert response.status_code == status.HTTP_200_OK, response.json()
        replica.refresh_from_db()
        assert replica.active is True
        assert [group["properties"][0]["value"] for group in replica.filters["groups"]] == ["b@example.com", "BR"]
        assert [group["rollout_percentage"] for group in replica.filters["groups"]] == [25, 0]

    def test_payloads_left_out_stay_per_project_until_they_replicate_again(self, _enabled: Any) -> None:
        self.source.filters = {**self.source.filters, "payloads": {"true": '"staging"'}}
        self.source.save()
        self._patch(self.source, {"replicate_to": [self.production.id], "replicated_parts": ["conditions"]})
        replica = self._replica()
        created_with = replica.filters["payloads"]
        replica.filters = {**replica.filters, "payloads": {"true": '"production"'}}
        replica.save()

        edited = {"groups": [COUNTRY], "payloads": {"true": '"staging edited"'}}
        self._patch(self.source, {"filters": edited})
        replica.refresh_from_db()
        kept = replica.filters["payloads"]
        response = self._patch(self.source, {"replicated_parts": ["conditions", "payloads"]})
        replica.refresh_from_db()

        assert created_with == {"true": '"staging"'}
        assert kept == {"true": '"production"'}
        assert replica.filters["groups"][0]["properties"][0]["key"] == "country"
        assert [target["replicated_parts"] for target in response.json()["replication"]] == [["conditions", "payloads"]]
        assert replica.filters["payloads"] == {"true": '"staging edited"'}

    def test_existing_flag_needs_confirmation_to_take_it_over(self, _enabled: Any) -> None:
        existing = FeatureFlag.objects.create(
            team=self.production, key="checkout", active=True, filters={"groups": [{**EMAIL, "rollout_percentage": 40}]}
        )

        refused = self._patch(self.source, {"replicate_to": [self.production.id]})
        taken_over = self._patch(self.source, {"replicate_to": [self.production.id], "take_over_existing_flags": True})

        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.json()["code"] == "replication_take_over_required"
        assert taken_over.status_code == status.HTTP_200_OK, taken_over.json()
        existing.refresh_from_db()
        assert existing.replica_of_id == self.source.id
        assert existing.active is True
        assert existing.filters["groups"][0]["rollout_percentage"] == 40

    @parameterized.expand(
        [
            ("rename", {"key": "renamed"}, "can't be renamed"),
            ("cohort", "cohort", "cohorts"),
        ]
    )
    def test_source_edits_that_break_replication_are_refused(
        self, _enabled: Any, _name: str, data: dict[str, Any] | str, message: str
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        if data == "cohort":
            cohort = Cohort.objects.create(
                team=self.team, name="Beta", groups=[{"properties": [EMAIL["properties"][0]]}]
            )
            data = {
                "filters": {
                    "groups": [
                        {"properties": [{"key": "id", "type": "cohort", "value": cohort.id}], "rollout_percentage": 100}
                    ]
                }
            }

        assert isinstance(data, dict)
        response = self._patch(self.source, data)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert message in str(response.json())

    def test_only_linked_projects_can_receive(self, _enabled: Any) -> None:
        unlinked = Team.objects.create(organization=self.organization, name="EU")

        response = self._patch(self.source, {"replicate_to": [unlinked.id]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not FeatureFlag.objects.filter(team=unlinked).exists()

    def test_removing_a_project_turns_the_replica_into_a_normal_flag(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})

        response = self._patch(self.source, {"replicate_to": []})

        assert response.status_code == status.HTTP_200_OK
        replica = self._replica()
        assert replica.replica_of_id is None
        assert not FeatureFlagReplica.objects.unscoped().exists()
        self.source.refresh_from_db()
        assert self.source.condition_ids is None

    def test_failure_in_one_project_is_stored_and_sync_now_retries(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        FeatureFlagReplicationLink.objects.unscoped().filter(target_team=self.production).delete()
        # Deleting the link outside the API leaves the row, so the next sync must fail on it.
        self._patch(self.source, {"name": "Checkout v2"})
        row = FeatureFlagReplica.objects.unscoped().get()
        assert row.status == "failed"
        assert "no longer receives flags" in (row.last_error or "")

        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=self.production)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/sync_replicas/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._replica().name == "Checkout v2"

    def test_preview_needs_a_link_to_the_project(self, _enabled: Any) -> None:
        unlinked = Team.objects.create(organization=self.organization, name="EU")
        FeatureFlag.objects.create(team=unlinked, key="checkout", filters={"groups": [EMAIL]})

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/?project_id={unlinked.id}"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "filters" not in str(response.json())

    def test_reordering_a_replica_keeps_each_rollout_on_its_condition(self, _enabled: Any) -> None:
        self.source.filters = {"groups": [EMAIL, COUNTRY]}
        self.source.save()
        self._patch(self.source, {"replicate_to": [self.production.id]})
        replica = self._replica()
        email, country = replica.filters["groups"]
        edit = self._patch(
            replica,
            {"filters": {"groups": [{**country, "rollout_percentage": 70}, {**email, "rollout_percentage": 20}]}},
        )
        assert edit.status_code == status.HTTP_200_OK, edit.json()

        self._patch(self.source, {"name": "Checkout v2"})

        replica.refresh_from_db()
        rollouts = {group["properties"][0]["key"]: group["rollout_percentage"] for group in replica.filters["groups"]}
        assert rollouts == {"email": 20, "country": 70}

    def test_deleting_the_source_turns_replicas_into_normal_flags(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})

        response = self._patch(self.source, {"deleted": True})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._replica().replica_of_id is None
        assert not FeatureFlagReplica.objects.unscoped().exists()
