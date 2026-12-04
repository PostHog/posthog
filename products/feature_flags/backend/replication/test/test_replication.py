from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from celery.exceptions import Retry
from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.approvals.backend.models import ApprovalPolicy, ChangeRequest
from products.approvals.backend.services import ChangeRequestService
from products.cohorts.backend.models.cohort import Cohort
from products.feature_flags.backend.encrypted_flag_payloads import REDACTED_PAYLOAD_VALUE, flag_payload_codec
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.tasks import sync_feature_flag_replicas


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

    def test_no_replicated_parts_stay_none_after_a_save_that_leaves_them_out(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id], "replicated_parts": []})

        response = self._patch(self.source, {"name": "Checkout v2"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [target["replicated_parts"] for target in response.json()["replication"]] == [[]]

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

    @parameterized.expand([("adding a project", "checkout"), ("creating a flag", "checkout-v2")])
    def test_an_approved_change_request_also_applies_the_projects(self, _enabled: Any, _name: str, key: str) -> None:
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.update",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )
        data = {"filters": {"groups": [{**EMAIL, "rollout_percentage": 50}]}, "replicate_to": [self.production.id]}

        with patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True):
            if key == self.source.key:
                response = self._patch(self.source, data)
            else:
                url = f"/api/projects/{self.team.id}/feature_flags/"
                response = self.client.post(url, {**data, "key": key}, format="json")
            assert response.status_code == status.HTTP_409_CONFLICT, response.json()
            with self.captureOnCommitCallbacks(execute=True):
                ChangeRequestService(
                    ChangeRequest.objects.get(id=response.json()["change_request_id"]), self.user
                ).approve()

        replica = FeatureFlag.objects.get(team=self.production, key=key)
        assert replica.replica_of_id == FeatureFlag.objects.get(team=self.team, key=key).id
        assert FeatureFlagReplica.objects.unscoped().get().status == "synced"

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

    def test_creating_a_flag_that_replicates_creates_the_replica(self, _enabled: Any) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                {"key": "signup", "filters": {"groups": [EMAIL]}, "replicate_to": [self.production.id]},
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        replica = FeatureFlag.objects.get(team=self.production, key="signup")
        assert replica.replica_of_id == response.json()["id"]

    def test_key_scoped_to_the_source_project_cannot_reach_a_target(self, _enabled: Any) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Scoped key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["*"],
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

        response = self._patch(self.source, {"replicate_to": [self.production.id]})
        preview = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/"
            f"?project_id={self.production.id}"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not FeatureFlag.objects.filter(team=self.production).exists()
        assert preview.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("adding the project", "flag rule"),
            ("adding the project", "private project"),
            ("sync now", "flag rule"),
            ("swapping condition IDs", "flag rule"),
        ]
    )
    def test_user_who_cannot_write_flags_in_the_target_is_refused(self, _enabled: Any, case: str, rule: str) -> None:
        if case != "adding the project":
            self.source.filters = {"groups": [EMAIL, COUNTRY]}
            self.source.save()
            self._patch(self.source, {"replicate_to": [self.production.id]})
            # The sync created the replica as this user, and a creator can always edit their own flag.
            FeatureFlag.objects.filter(team=self.production).update(created_by=None)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        if rule == "private project":
            AccessControl.objects.create(
                resource="project", resource_id=str(self.production.id), team=self.production, access_level="none"
            )
        else:
            AccessControl.objects.create(
                resource="feature_flag", resource_id=None, team=self.production, access_level="viewer"
            )
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        if case == "sync now":
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/sync_replicas/"
                )
            assert FeatureFlagReplica.objects.unscoped().get().status == "synced"
        elif case == "swapping condition IDs":
            # Each replica keeps its rollouts by condition ID, so new IDs alone change who gets the flag there.
            condition_ids = FeatureFlag.objects.get(pk=self.source.pk).condition_ids
            assert condition_ids is not None
            response = self._patch(self.source, {"condition_ids": condition_ids[::-1]})
            assert FeatureFlag.objects.get(pk=self.source.pk).condition_ids == condition_ids
        else:
            response = self._patch(self.source, {"replicate_to": [self.production.id]})
            assert not FeatureFlag.objects.filter(team=self.production).exists()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_a_retried_sync_keeps_the_flag_and_leaves_the_acting_user(self, _enabled: Any) -> None:
        with (
            patch("products.feature_flags.backend.tasks.sync_replicas", return_value=[7]),
            pytest.raises(Retry) as retry,
        ):
            sync_feature_flag_replicas.apply(args=(self.source.pk,), kwargs={"acting_user_id": self.user.pk})

        # The worker runs the retry from this signature, so it must call the task without a duplicate argument.
        with patch("products.feature_flags.backend.tasks.sync_replicas", return_value=[]) as sync:
            sync_feature_flag_replicas.apply(args=retry.value.sig.args, kwargs=retry.value.sig.kwargs).get()

        sync.assert_called_once_with(self.source.pk, acting_user_id=None, replica_ids=[7], final_attempt=False)

    def test_preview_needs_a_link_to_the_project(self, _enabled: Any) -> None:
        unlinked = Team.objects.create(organization=self.organization, name="EU")
        FeatureFlag.objects.create(team=unlinked, key="checkout", filters={"groups": [EMAIL]})

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/?project_id={unlinked.id}"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "filters" not in str(response.json())

    def test_preview_redacts_encrypted_payloads_outside_a_personal_api_key(self, _enabled: Any) -> None:
        secret = flag_payload_codec().encrypt(b'"secret"').decode()
        self.source.filters = {**self.source.filters, "payloads": {"true": secret}}
        self.source.has_encrypted_payloads = True
        self.source.save()

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/"
            f"?project_id={self.production.id}"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["replicated"]["filters"]["payloads"] == {"true": REDACTED_PAYLOAD_VALUE}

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
