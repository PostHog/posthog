from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import OperationalError

from celery.exceptions import Retry
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.constants import AvailableFeature
from posthog.models.file_system.file_system import FileSystem
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.models.access_control import AccessControl
from products.approvals.backend.models import ApprovalPolicy, ChangeRequest
from products.approvals.backend.services import ChangeRequestService
from products.cohorts.backend.models.cohort import Cohort
from products.feature_flags.backend.encrypted_flag_payloads import (
    REDACTED_PAYLOAD_VALUE,
    flag_payload_codec,
    get_decrypted_flag_payloads,
)
from products.feature_flags.backend.facade.api import update_flag
from products.feature_flags.backend.facade.replication import TAKE_OVER_REQUIRED_CODE, plan_source_save
from products.feature_flags.backend.flag_copy import write_flag_to_project
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.replication import FeatureFlagReplica, FeatureFlagReplicationLink
from products.feature_flags.backend.replication.blockers import EARLY_ACCESS_BLOCKER, flag_replication_blockers
from products.feature_flags.backend.replication.replica_data import replicated_flag_data
from products.feature_flags.backend.replication.sync import RETRIES_EXHAUSTED_ERROR, sync_replicas
from products.feature_flags.backend.tasks import SYNC_REPLICAS_MAX_RETRIES, sync_feature_flag_replicas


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

    def _use_a_personal_api_key(self, scoped_teams: list[int] | None) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["*"],
            scoped_teams=scoped_teams,
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key_value}")

    def _encrypt_source_payload(self) -> None:
        self.source.filters = {
            **self.source.filters,
            "payloads": {"true": flag_payload_codec().encrypt(b'"secret"').decode()},
        }
        self.source.has_encrypted_payloads = True
        self.source.is_remote_configuration = True
        self.source.save()

    def _add_approval_policy(self, team: Team) -> None:
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=team,
            action_key="feature_flag.update",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )

    def _restrict_flags_in_production(self, rule: str, team: Team | None = None) -> None:
        team = team or self.production
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        if rule == "private project":
            AccessControl.objects.create(resource="project", resource_id=str(team.id), team=team, access_level="none")
        else:
            AccessControl.objects.create(resource="feature_flag", resource_id=None, team=team, access_level="viewer")
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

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
        assert refused.json()["code"] == TAKE_OVER_REQUIRED_CODE
        assert taken_over.status_code == status.HTTP_200_OK, taken_over.json()
        existing.refresh_from_db()
        assert existing.replica_of_id == self.source.id
        assert existing.active is True
        assert existing.filters["groups"][0]["rollout_percentage"] == 40

    @parameterized.expand([("adding a project", "checkout"), ("creating a flag", "checkout-v2")])
    def test_an_approved_change_request_also_applies_the_projects(self, _enabled: Any, _name: str, key: str) -> None:
        self._add_approval_policy(self.team)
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
            ("rename", {"key": "renamed"}, "key", "can't be renamed"),
            ("cohort", "cohort", "filters", "cohorts"),
            (
                "condition IDs of another length",
                {"filters": {"groups": [EMAIL]}, "condition_ids": [None, None]},
                "condition_ids",
                "Send one condition ID for each release condition.",
            ),
            ("several conditions changed without IDs", "two edits", "filters", "Change one condition at a time"),
        ]
    )
    def test_source_edits_that_break_replication_are_refused(
        self, _enabled: Any, _name: str, data: dict[str, Any] | str, attr: str, message: str
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        if data == "two edits":
            self._patch(self.source, {"filters": {"groups": [EMAIL, COUNTRY]}})
            data = {"filters": {"groups": [_condition("plan", "pro"), _condition("city", "Porto Alegre")]}}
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
        assert (response.json()["attr"], message in response.json()["detail"]) == (attr, True)

    def test_only_linked_projects_can_receive(self, _enabled: Any) -> None:
        unlinked = Team.objects.create(organization=self.organization, name="EU")

        response = self._patch(self.source, {"replicate_to": [unlinked.id]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not FeatureFlag.objects.filter(team=unlinked).exists()

    @parameterized.expand([("removing every project",), ("replacing every project",)])
    def test_removing_a_project_turns_the_replica_into_a_normal_flag(self, _enabled: Any, case: str) -> None:
        eu = Team.objects.create(organization=self.organization, name="EU")
        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=eu)
        self._patch(self.source, {"replicate_to": [self.production.id]})

        response = self._patch(self.source, {"replicate_to": [eu.id] if case == "replacing every project" else []})

        assert response.status_code == status.HTTP_200_OK, response.json()
        replica = self._replica()
        assert replica.replica_of_id is None
        assert not FeatureFlagReplica.objects.unscoped().filter(target_team=self.production).exists()
        self.source.refresh_from_db()
        if case == "replacing every project":
            # The source still replicates, so a later edit still needs access to the new project.
            assert self.source.condition_ids is not None
            assert FeatureFlag.objects.get(team=eu, key="checkout").replica_of_id == self.source.id
        else:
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

    @parameterized.expand(
        [
            ("adding the project", "the source project", status.HTTP_403_FORBIDDEN),
            ("adding the project", "both projects", status.HTTP_200_OK),
            ("editing a condition", "the source project", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_a_scoped_key_writes_only_the_targets_in_its_scope(
        self, _enabled: Any, case: str, scope: str, expected_status: int
    ) -> None:
        if case == "editing a condition":
            self._patch(self.source, {"replicate_to": [self.production.id]})
        self._use_a_personal_api_key(
            scoped_teams=[self.team.id] if scope == "the source project" else [self.team.id, self.production.id]
        )

        if case == "editing a condition":
            response = self._patch(self.source, {"filters": {"groups": [COUNTRY]}})
        else:
            response = self._patch(self.source, {"replicate_to": [self.production.id]})

        assert response.status_code == expected_status, response.json()
        replica = FeatureFlag.objects.filter(team=self.production, key="checkout").first()
        if case == "editing a condition":
            assert replica is not None
            assert replica.filters["groups"][0]["properties"][0]["key"] == "email"
        elif expected_status == status.HTTP_200_OK:
            assert replica is not None
            assert replica.replica_of_id == self.source.id
        else:
            assert replica is None
            preview = self.client.get(
                f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/"
                f"?target_project_id={self.production.id}"
            )
            assert preview.status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("adding the project", "flag rule", status.HTTP_403_FORBIDDEN),
            ("adding the project", "private project", status.HTTP_403_FORBIDDEN),
            ("sync now", "flag rule", status.HTTP_403_FORBIDDEN),
            ("swapping condition IDs", "flag rule", status.HTTP_200_OK),
            ("turning the source off", "flag rule", status.HTTP_200_OK),
            ("turning the source off from an editor opened before another edit", "flag rule", status.HTTP_200_OK),
            ("changing a rollout", "private project", status.HTTP_200_OK),
            ("changing a rollout of an encrypted flag", "flag rule", status.HTTP_200_OK),
            ("turning the encrypted source off", "flag rule", status.HTTP_200_OK),
            ("turning payload encryption off", "flag rule", status.HTTP_403_FORBIDDEN),
            ("editing a condition", "flag rule", status.HTTP_403_FORBIDDEN),
            ("editing a condition", "private project", status.HTTP_403_FORBIDDEN),
            ("editing a condition before the first sync", "flag rule", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_user_who_cannot_write_flags_in_the_target_can_only_change_on_off_and_rollout(
        self, _enabled: Any, case: str, rule: str, expected_status: int
    ) -> None:
        if case != "adding the project":
            self.source.filters = {"groups": [EMAIL, COUNTRY]}
            self.source.save()
            if "encrypt" in case:
                self._encrypt_source_payload()
            if case.endswith("before the first sync"):
                # Without the on-commit sync, the row stays pending and there is no replica yet.
                self.client.patch(
                    f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/",
                    {"replicate_to": [self.production.id]},
                    format="json",
                )
            else:
                self._patch(self.source, {"replicate_to": [self.production.id]})
            # The sync created the replica as this user, and a creator can always edit their own flag.
            FeatureFlag.objects.filter(team=self.production).update(created_by=None)
        if case.endswith("before another edit"):
            # Saved through the API, so the editor loads the filters in the shape the serializer stores.
            self._patch(self.source, {"filters": {"groups": [EMAIL, COUNTRY]}})
            editor = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/").json()
            self._patch(self.source, {"filters": {"groups": [EMAIL, COUNTRY, _condition("plan", "pro")]}})
        self._restrict_flags_in_production(rule)

        if case in ("turning the source off", "turning the encrypted source off"):
            response = self._patch(self.source, {"active": False})
        elif case.endswith("before another edit"):
            # The editor sends back every field it loaded, and only `active` differs from what it loaded.
            loaded = {field: editor[field] for field in ("name", "filters", "condition_ids", "active")}
            response = self._patch(
                self.source, {**loaded, "active": False, "version": editor["version"], "original_flag": loaded}
            )
            source = FeatureFlag.objects.get(pk=self.source.pk)
            assert (source.active, len(source.filters["groups"])) == (False, 3)
        elif case == "turning payload encryption off":
            response = self._patch(self.source, {"has_encrypted_payloads": False})
        elif case.startswith("changing a rollout"):
            response = self._patch(self.source, {"filters": {"groups": [{**EMAIL, "rollout_percentage": 30}, COUNTRY]}})
        elif case == "editing a condition before the first sync":
            response = self._patch(
                self.source, {"filters": {"groups": [_condition("email", "b@example.com"), COUNTRY]}}
            )
            assert FeatureFlag.objects.get(pk=self.source.pk).filters["groups"][0]["properties"][0]["value"] == (
                "a@example.com"
            )
        elif case == "editing a condition":
            response = self._patch(
                self.source, {"filters": {"groups": [_condition("email", "b@example.com"), COUNTRY]}}
            )
            assert self._replica().filters["groups"][0]["properties"][0]["value"] == "a@example.com"
        elif case == "sync now":
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/sync_replicas/"
                )
            assert FeatureFlagReplica.objects.unscoped().get().status == "synced"
        elif case == "swapping condition IDs":
            condition_ids = FeatureFlag.objects.get(pk=self.source.pk).condition_ids
            assert condition_ids is not None
            response = self._patch(self.source, {"condition_ids": condition_ids[::-1]})
            assert FeatureFlag.objects.get(pk=self.source.pk).condition_ids == condition_ids
        else:
            response = self._patch(self.source, {"replicate_to": [self.production.id]})
            assert not FeatureFlag.objects.filter(team=self.production).exists()

        assert response.status_code == expected_status, response.json()
        if case != "adding the project" and expected_status == status.HTTP_200_OK:
            assert FeatureFlagReplica.objects.unscoped().get().status == "synced"

    @parameterized.expand(
        [
            ("changing a payload", ["conditions"], {"groups": [EMAIL], "payloads": {"true": '"staging"'}}),
            ("adding a release condition", ["payloads"], {"groups": [EMAIL, COUNTRY]}),
        ]
    )
    def test_a_change_to_a_part_that_does_not_replicate_leaves_the_replicas_synced(
        self, _enabled: Any, _name: str, parts: list[str], filters: dict[str, Any]
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id], "replicated_parts": parts})
        FeatureFlag.objects.filter(team=self.production).update(created_by=None)
        self._restrict_flags_in_production("flag rule")

        response = self._patch(self.source, {"filters": filters})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert FeatureFlagReplica.objects.unscoped().get().status == "synced"

    @parameterized.expand(
        [
            ("renaming", {"key": "renamed"}, ValidationError, "can't be renamed"),
            ("choosing the projects", "replicate_to", PermissionDenied, "Only a person can choose"),
            ("changing a condition", {"filters": {"groups": [COUNTRY]}}, PermissionDenied, "Only a person can change"),
        ]
    )
    def test_a_save_with_nobody_behind_it_cannot_change_what_replicates(
        self, _enabled: Any, _name: str, data: dict[str, Any] | str, error: type[Exception], message: str
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        source = FeatureFlag.objects.get(pk=self.source.pk)
        if data == "replicate_to":
            eu = Team.objects.create(organization=self.organization, name="EU")
            FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=eu)
            data = {"replicate_to": [self.production.id, eu.id]}
        assert isinstance(data, dict)

        with pytest.raises(error, match=message):
            update_flag(source, data, team=self.team, user=None)

        source.refresh_from_db()
        assert (source.key, source.filters["groups"]) == ("checkout", [EMAIL])
        assert FeatureFlagReplica.objects.unscoped().count() == 1

    @parameterized.expand(
        [
            ("private project", "has a flag with that key", "You can't access project {id}."),
            ("private project", "has no such flag", "You can't access project {id}."),
            ("flag rule", "has a flag with that key", "You can't edit this flag in Production."),
            ("flag rule", "has no such flag", "You can't create flags in Production."),
        ]
    )
    def test_adding_a_project_the_user_cannot_write_is_refused(
        self, _enabled: Any, rule: str, case: str, error: str
    ) -> None:
        if case == "has a flag with that key":
            FeatureFlag.objects.create(team=self.production, key="checkout", filters={"groups": [EMAIL]})
        self._restrict_flags_in_production(rule)

        response = self._patch(self.source, {"replicate_to": [self.production.id], "take_over_existing_flags": True})

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert response.json()["detail"] == error.format(id=self.production.id)
        assert not FeatureFlagReplica.objects.unscoped().exists()

    def test_replicate_to_takes_at_most_50_projects(self, _enabled: Any) -> None:
        response = self._patch(self.source, {"replicate_to": [self.production.id] * 51})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "replicate_to"
        assert not FeatureFlagReplica.objects.unscoped().exists()

    @parameterized.expand(
        [
            ("replication", "can access"),
            ("replication", "cannot access"),
            ("replica_of", "can access"),
            ("replica_of", "cannot access"),
        ]
    )
    def test_a_reader_sees_details_of_the_other_project_only_with_access_to_it(
        self, _enabled: Any, field: str, access: str
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        replica = self._replica()
        visible = access == "can access"
        if not visible:
            self._restrict_flags_in_production(
                "private project", team=self.production if field == "replication" else self.team
            )
        flag = self.source if field == "replication" else replica

        response = self.client.get(f"/api/projects/{flag.team_id}/feature_flags/{flag.id}/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        if field == "replication":
            target = response.json()["replication"][0]
            assert {key: target[key] for key in ("project_id", "project_name", "replica_flag_id", "last_error")} == {
                "project_id": self.production.id,
                "project_name": "Production" if visible else None,
                "replica_flag_id": replica.id if visible else None,
                "last_error": None,
            }
        else:
            assert response.json()["replica_of"] == {
                "flag_id": self.source.id if visible else None,
                "flag_key": "checkout" if visible else None,
                "project_id": self.team.id,
                "project_name": self.team.name if visible else None,
            }

    @parameterized.expand([("replication",), ("replica_of",)])
    def test_the_flag_list_shows_replication_on_both_sides(self, _enabled: Any, field: str) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        team = self.team if field == "replication" else self.production

        response = self.client.get(f"/api/projects/{team.id}/feature_flags/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        (flag,) = [flag for flag in response.json()["results"] if flag["key"] == "checkout"]
        if field == "replication":
            assert [(target["project_id"], target["status"]) for target in flag["replication"]] == [
                (self.production.id, "synced")
            ]
        else:
            assert (flag["replica_of"]["flag_id"], flag["replica_of"]["project_id"]) == (self.source.id, self.team.id)

    @parameterized.expand(
        [
            ("sending projects to a replica", "A replica can't replicate to other projects."),
            ("taking over a replica of another flag", "already replicates another flag"),
            ("sending projects from a flag in early access", EARLY_ACCESS_BLOCKER),
            ("taking over a flag in early access", EARLY_ACCESS_BLOCKER),
            # The new rules format takes its own write path, which refuses the field itself.
            ("sending projects from a flag in the new rules format", "cannot be updated on this flag: replicate_to"),
        ]
    )
    def test_replicate_to_refuses_flags_that_cannot_replicate(self, _enabled: Any, case: str, message: str) -> None:
        if case == "sending projects to a replica":
            self._patch(self.source, {"replicate_to": [self.production.id]})
            response = self._patch(self._replica(), {"replicate_to": [self.team.id]})
        elif case.startswith("sending projects from"):
            new_rules = case.endswith("new rules format")
            filters = {"version": 2, "rules": []} if new_rules else {"groups": [EMAIL], "feature_enrollment": True}
            FeatureFlag.objects.filter(pk=self.source.pk).update(filters=filters)
            response = self._patch(self.source, {"replicate_to": [self.production.id]})
        elif case == "taking over a flag in early access":
            FeatureFlag.objects.create(
                team=self.production, key="checkout", filters={"groups": [EMAIL], "feature_enrollment": True}
            )
            response = self._patch(
                self.source, {"replicate_to": [self.production.id], "take_over_existing_flags": True}
            )
        else:
            other = FeatureFlag.objects.create(team=self.team, key="other", filters={"groups": [EMAIL]})
            FeatureFlag.objects.create(
                team=self.production, key="checkout", filters={"groups": [EMAIL]}, replica_of=other
            )
            response = self._patch(
                self.source, {"replicate_to": [self.production.id], "take_over_existing_flags": True}
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert message in response.json()["detail"]

    def test_turning_remote_configuration_on_reaches_the_replica(self, _enabled: Any) -> None:
        self.source.filters = {**self.source.filters, "payloads": {"true": '"config"'}}
        self.source.save()
        self._patch(self.source, {"replicate_to": [self.production.id]})

        response = self._patch(self.source, {"is_remote_configuration": True})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._replica().is_remote_configuration is True

    @parameterized.expand(
        [
            ("can't edit the replica", "You can't edit this flag in Production."),
            ("can't create flags", "You can't create flags in Production."),
            ("has a flag with that key", "A flag with this key already exists in Production."),
            ("is no longer active", "Nobody can sync this project."),
            ("deleted replica", "The flag was deleted in Production."),
            ("approval policy", "An approval policy covers flag changes in Production"),
            ("approval policy added during the sync", "An approval policy covers flag changes in Production"),
            ("source in early access", "Flags with an early access feature can't replicate yet."),
            ("replica in early access", "The flag in Production: Flags with an early access feature"),
        ]
    )
    def test_a_sync_that_cannot_write_the_target_fails_and_leaves_it_unchanged(
        self, _enabled: Any, case: str, error: str
    ) -> None:
        if case in ("can't create flags", "has a flag with that key"):
            # The save adds the project, and the sync runs after the target changed.
            response = self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/",
                {"replicate_to": [self.production.id]},
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
        else:
            self._patch(self.source, {"replicate_to": [self.production.id]})
            FeatureFlag.objects.filter(pk=self.source.pk).update(name="Checkout v2")
        if case == "can't edit the replica":
            FeatureFlag.objects.filter(team=self.production).update(created_by=None)
            self._restrict_flags_in_production("flag rule")
        elif case == "can't create flags":
            self._restrict_flags_in_production("flag rule")
        elif case == "has a flag with that key":
            FeatureFlag.objects.create(team=self.production, key="checkout", name="Checkout", filters={"groups": []})
        elif case == "is no longer active":
            self.user.is_active = False
            self.user.save()
        elif case == "approval policy":
            self._add_approval_policy(self.production)
        elif case == "approval policy added during the sync":
            # A policy gates a change of release conditions, not of a name.
            FeatureFlag.objects.filter(pk=self.source.pk).update(
                filters={"groups": [_condition("email", "b@example.com")]}
            )
        elif case == "source in early access":
            FeatureFlag.objects.filter(pk=self.source.pk).update(
                filters={**self.source.filters, "feature_enrollment": True}
            )
        elif case == "replica in early access":
            replica = self._replica()
            FeatureFlag.objects.filter(pk=replica.pk).update(filters={**replica.filters, "feature_enrollment": True})
        elif case == "deleted replica":
            FeatureFlag.objects.filter(team=self.production).update(deleted=True)

        def add_a_policy_then_read(*args: Any, **kwargs: Any) -> Any:
            # The policy commits after the sync checked the target and before it writes the replica.
            self._add_approval_policy(self.production)
            return replicated_flag_data(*args, **kwargs)

        with (
            patch(
                "products.feature_flags.backend.replication.sync.replicated_flag_data",
                side_effect=add_a_policy_then_read if case == "approval policy added during the sync" else None,
                wraps=replicated_flag_data,
            ),
            patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True),
        ):
            sync_replicas(self.source.pk)

        row = FeatureFlagReplica.objects.unscoped().get()
        assert row.status == "failed"
        assert (row.last_error or "").startswith(error)
        replicas = FeatureFlag.objects_including_soft_deleted.filter(team=self.production)
        if case == "can't create flags":
            assert not replicas.exists()
        else:
            replica = replicas.get()
            assert (replica.name, replica.replica_of_id is None) == ("Checkout", case == "has a flag with that key")

    @parameterized.expand([("a key scoped to the source project",), ("a user who can't edit the target",)])
    def test_editing_a_schedule_into_a_change_that_replicates_needs_the_targets(
        self, _enabled: Any, editor: str
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        FeatureFlag.objects.filter(team=self.production).update(created_by=None)
        if editor == "a key scoped to the source project":
            self._use_a_personal_api_key(scoped_teams=[self.team.id])
        schedule = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            {
                "record_id": str(self.source.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": False},
                "scheduled_at": "2099-01-01T00:00:00Z",
            },
            format="json",
        )
        assert schedule.status_code == status.HTTP_201_CREATED, schedule.json()
        if editor == "a user who can't edit the target":
            self._restrict_flags_in_production("flag rule")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/scheduled_changes/{schedule.json()['id']}/",
            {
                "payload": {
                    "operation": "update_variants",
                    "value": {"variants": [{"key": "a", "rollout_percentage": 100}], "payloads": {}},
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_a_scheduled_change_to_the_source_reaches_the_replica(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        source = FeatureFlag.objects.get(pk=self.source.pk)

        with self.captureOnCommitCallbacks(execute=True):
            source.scheduled_changes_dispatcher(
                {"operation": "add_release_condition", "value": {"groups": [COUNTRY]}}, user=self.user
            )

        assert [group["properties"][0]["key"] for group in self._replica().filters["groups"]] == ["email", "country"]

    def test_copying_a_flag_over_a_replica_keeps_it_a_replica(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})

        response = self.client.post(
            f"/api/organizations/{self.organization.id}/feature_flags/copy_flags/",
            {"feature_flag_key": "checkout", "from_project": self.team.id, "target_project_ids": [self.production.id]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        replica = self._replica()
        assert replica.replica_of_id == self.source.id
        assert replica.condition_ids is not None
        assert len(replica.condition_ids) == len(replica.filters["groups"])

    def test_a_link_removed_after_the_save_was_checked_refuses_the_project(self, _enabled: Any) -> None:
        def plan_then_remove_the_link(*args: Any, **kwargs: Any) -> Any:
            plan = plan_source_save(*args, **kwargs)
            FeatureFlagReplicationLink.objects.unscoped().filter(target_team=self.production).delete()
            return plan

        with patch(
            "products.feature_flags.backend.api.feature_flag.plan_source_save", side_effect=plan_then_remove_the_link
        ):
            response = self._patch(self.source, {"replicate_to": [self.production.id]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not FeatureFlagReplica.objects.unscoped().exists()
        assert FeatureFlag.objects.get(pk=self.source.pk).condition_ids is None

    def test_a_rollout_edit_in_the_target_during_a_sync_is_kept(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        replica = self._replica()
        FeatureFlag.objects.filter(pk=self.source.pk).update(name="Checkout v2")
        edited_filters = {**replica.filters, "groups": [{**replica.filters["groups"][0], "rollout_percentage": 25}]}

        def edit_the_rollout_then_check(source: FeatureFlag) -> list[str]:
            # The edit commits after the sync read its replication row and before it writes the replica.
            FeatureFlag.objects.filter(pk=replica.pk).update(filters=edited_filters)
            return flag_replication_blockers(source)

        with patch(
            "products.feature_flags.backend.replication.sync.flag_replication_blockers",
            side_effect=edit_the_rollout_then_check,
        ):
            sync_replicas(self.source.pk)

        replica.refresh_from_db()
        assert (replica.name, replica.filters["groups"][0]["rollout_percentage"]) == ("Checkout v2", 25)

    def test_a_database_error_before_the_targets_retries_the_whole_sync(self, _enabled: Any) -> None:
        with (
            patch(
                "products.feature_flags.backend.replication.sync.attached_replica_ids",
                side_effect=OperationalError("connection lost"),
            ),
            pytest.raises(Retry) as retry,
        ):
            sync_feature_flag_replicas.apply(args=(self.source.pk,), kwargs={"acting_user_id": self.user.pk})

        assert (retry.value.sig.args, retry.value.sig.kwargs) == ((self.source.pk,), {"acting_user_id": self.user.pk})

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

    @parameterized.expand(
        [
            ("an unlinked project", status.HTTP_404_NOT_FOUND),
            ("a linked project the user cannot access", status.HTTP_404_NOT_FOUND),
            ("a flag the user cannot edit there", status.HTTP_403_FORBIDDEN),
            ("a source in the new rules format", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_preview_needs_access_to_the_target_flag_and_a_flag_that_can_replicate(
        self, _enabled: Any, case: str, expected_status: int
    ) -> None:
        target = (
            Team.objects.create(organization=self.organization, name="EU")
            if case == "an unlinked project"
            else self.production
        )
        if case == "a linked project the user cannot access":
            self._restrict_flags_in_production("private project")
        elif case == "a flag the user cannot edit there":
            self._restrict_flags_in_production("flag rule")
        elif case == "a source in the new rules format":
            FeatureFlag.objects.filter(pk=self.source.pk).update(filters={"version": 2, "rules": []})
        FeatureFlag.objects.create(team=target, key="checkout", filters={"groups": [EMAIL]})

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/?target_project_id={target.id}"
        )

        assert response.status_code == expected_status, response.json()
        assert "filters" not in str(response.json())

    @parameterized.expand(
        [
            ("a session", REDACTED_PAYLOAD_VALUE, REDACTED_PAYLOAD_VALUE),
            ("a personal API key", '"secret"', '"production"'),
        ]
    )
    def test_preview_shows_encrypted_payloads_only_to_a_personal_api_key(
        self, _enabled: Any, reader: str, replicated_payload: str, existing_payload: str
    ) -> None:
        self._encrypt_source_payload()
        if reader == "a personal API key":
            self._use_a_personal_api_key(scoped_teams=None)
        FeatureFlag.objects.create(
            team=self.production,
            key="checkout",
            filters={"groups": [EMAIL], "payloads": {"true": flag_payload_codec().encrypt(b'"production"').decode()}},
            has_encrypted_payloads=True,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/replication_preview/"
            f"?target_project_id={self.production.id}"
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["replicated"]["filters"]["payloads"] == {"true": replicated_payload}
        assert response.json()["existing_flag"]["filters"]["payloads"] == {"true": existing_payload}
        assert response.json()["blockers"] == []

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

    @parameterized.expand([("the flag API",), ("bulk delete",), ("the trash",)])
    def test_deleting_the_source_turns_replicas_into_normal_flags(self, _enabled: Any, path: str) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        flag_url = f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/"

        with self.captureOnCommitCallbacks(execute=True):
            if path == "the flag API":
                response = self.client.patch(flag_url, {"deleted": True}, format="json")
            elif path == "bulk delete":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/bulk_delete/", {"ids": [self.source.id]}, format="json"
                )
            else:
                entry = FileSystem.objects.get(team=self.team, type="feature_flag", ref=str(self.source.id))
                response = self.client.delete(f"/api/projects/{self.team.id}/file_system/{entry.id}/")

        assert response.status_code in (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT), response.content
        assert FeatureFlag.objects_including_soft_deleted.get(pk=self.source.pk).deleted is True
        assert self._replica().replica_of_id is None
        assert not FeatureFlagReplica.objects.unscoped().exists()

    def test_reordered_conditions_with_stale_condition_ids_keep_each_rollout(self, _enabled: Any) -> None:
        self.source.filters = {"groups": [EMAIL, COUNTRY]}
        self.source.save()
        self._patch(self.source, {"replicate_to": [self.production.id]})
        replica = self._replica()
        email, country = replica.filters["groups"]
        replica.filters = {
            **replica.filters,
            "groups": [{**email, "rollout_percentage": 25}, {**country, "rollout_percentage": 70}],
        }
        replica.save()
        stored_ids = FeatureFlag.objects.get(pk=self.source.pk).condition_ids

        response = self._patch(self.source, {"filters": {"groups": [COUNTRY, EMAIL]}, "condition_ids": stored_ids})

        assert response.status_code == status.HTTP_200_OK, response.json()
        replica.refresh_from_db()
        rollouts = {group["properties"][0]["key"]: group["rollout_percentage"] for group in replica.filters["groups"]}
        assert rollouts == {"email": 25, "country": 70}

    def test_a_save_that_another_save_overtook_is_refused(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})

        def plan_then_add_a_condition(*args: Any, **kwargs: Any) -> Any:
            plan = plan_source_save(*args, **kwargs)
            version = FeatureFlag.objects.get(pk=self.source.pk).version or 0
            FeatureFlag.objects.filter(pk=self.source.pk).update(
                filters={"groups": [EMAIL, COUNTRY]}, version=version + 1
            )
            return plan

        with patch(
            "products.feature_flags.backend.api.feature_flag.plan_source_save", side_effect=plan_then_add_a_condition
        ):
            response = self._patch(FeatureFlag.objects.get(pk=self.source.pk), {"name": "Checkout v2"})

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert FeatureFlag.objects.get(pk=self.source.pk).name == "Checkout"

    def test_a_stale_save_after_the_source_stopped_replicating_is_refused(self, _enabled: Any) -> None:
        # Saved through the API, so the editor loads the filters in the shape the serializer stores.
        self._patch(self.source, {"filters": {"groups": [EMAIL]}, "replicate_to": [self.production.id]})
        editor = self.client.get(f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/").json()
        self._patch(self.source, {"name": "Checkout v2"})

        def plan_then_stop_replicating(*args: Any, **kwargs: Any) -> Any:
            plan = plan_source_save(*args, **kwargs)
            # The last target went away, which clears the condition IDs without a new version of the flag.
            FeatureFlag.objects.filter(pk=self.source.pk).update(condition_ids=None)
            return plan

        # An API client that sends its condition IDs without them in original_flag.
        original = {field: editor[field] for field in ("filters", "active")}
        with patch(
            "products.feature_flags.backend.api.feature_flag.plan_source_save", side_effect=plan_then_stop_replicating
        ):
            response = self._patch(
                self.source,
                {
                    **original,
                    "condition_ids": editor["condition_ids"],
                    "active": False,
                    "version": editor["version"],
                    "original_flag": original,
                },
            )

        assert response.status_code == status.HTTP_409_CONFLICT, response.json()
        assert FeatureFlag.objects.get(pk=self.source.pk).active is True

    def test_a_stale_name_only_save_keeps_the_condition_ids_of_the_stored_conditions(self, _enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        stale_version = FeatureFlag.objects.get(pk=self.source.pk).version
        self._patch(self.source, {"filters": {"groups": [EMAIL, COUNTRY]}})
        # As the serializer reads them, so the stale save sees its filters as unchanged and drops them.
        stale_filters = {
            "groups": [{**EMAIL, "aggregation_group_type_index": None}],
            "aggregation_group_type_index": None,
        }

        response = self._patch(
            self.source,
            {
                "name": "Checkout v2",
                "filters": stale_filters,
                "version": stale_version,
                "original_flag": {"name": "Checkout", "filters": stale_filters},
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        source = FeatureFlag.objects.get(pk=self.source.pk)
        assert source.name == "Checkout v2"
        assert source.condition_ids is not None
        assert len(source.condition_ids) == len(source.filters["groups"]) == 2

    @parameterized.expand(
        [
            ("update_variants", ["conditions", "payloads"], status.HTTP_403_FORBIDDEN),
            ("add_release_condition", ["conditions", "payloads"], status.HTTP_403_FORBIDDEN),
            ("add_release_condition", ["payloads"], status.HTTP_201_CREATED),
        ]
    )
    def test_key_scoped_to_the_source_project_can_schedule_only_changes_that_do_not_replicate(
        self, _enabled: Any, operation: str, parts: list[str], expected_status: int
    ) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id], "replicated_parts": parts})
        self._use_a_personal_api_key(scoped_teams=[self.team.id])
        value: dict[str, Any] = (
            {"variants": [{"key": "a", "rollout_percentage": 100}], "payloads": {}}
            if operation == "update_variants"
            else {"groups": [COUNTRY], "payloads": {}, "multivariate": None}
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            {
                "record_id": str(self.source.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": operation, "value": value},
                "scheduled_at": "2099-01-01T00:00:00Z",
            },
            format="json",
        )

        assert response.status_code == expected_status, response.json()

    def test_approval_policy_in_the_target_refuses_the_project(self, _enabled: Any) -> None:
        self._add_approval_policy(self.production)

        response = self._patch(self.source, {"replicate_to": [self.production.id]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "approval policy" in str(response.json())
        assert not FeatureFlag.objects.filter(team=self.production).exists()

    @parameterized.expand([("adding a project",), ("sync now",), ("preview",)])
    def test_replication_needs_the_feature_flag(self, enabled: Any, case: str) -> None:
        enabled.return_value = False
        flag_url = f"/api/projects/{self.team.id}/feature_flags/{self.source.id}/"

        if case == "adding a project":
            response = self._patch(self.source, {"replicate_to": [self.production.id]})
        elif case == "sync now":
            response = self.client.post(f"{flag_url}sync_replicas/")
        else:
            response = self.client.get(f"{flag_url}replication_preview/?target_project_id={self.production.id}")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert not FeatureFlag.objects.filter(team=self.production).exists()

    def test_source_edits_stop_replicating_when_the_feature_flag_turns_off(self, enabled: Any) -> None:
        self._patch(self.source, {"replicate_to": [self.production.id]})
        enabled.return_value = False

        response = self._patch(self.source, {"name": "Checkout v2"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._replica().name == "Checkout"
        assert FeatureFlagReplica.objects.unscoped().get().status == "failed"

    def test_a_target_that_keeps_failing_is_marked_failed_and_the_others_sync(self, _enabled: Any) -> None:
        broken = Team.objects.create(organization=self.organization, name="Broken")
        FeatureFlagReplicationLink.objects.unscoped().create(team=self.team, target_team=broken)
        self._patch(self.source, {"replicate_to": [self.production.id, broken.id]})
        FeatureFlag.objects.filter(pk=self.source.pk).update(name="Checkout v2")

        def write_or_fail(*args: Any, team: Team, **kwargs: Any) -> FeatureFlag:
            if team.pk == broken.pk:
                raise RuntimeError("write failed")
            return write_flag_to_project(*args, team=team, **kwargs)

        with patch("products.feature_flags.backend.replication.sync.write_flag_to_project", side_effect=write_or_fail):
            with pytest.raises(Retry) as retry:
                sync_feature_flag_replicas.apply(args=(self.source.pk,))
            broken_row = FeatureFlagReplica.objects.unscoped().get(target_team=broken)
            assert broken_row.status != "failed"
            assert retry.value.sig.kwargs == {"acting_user_id": None, "replica_ids": [broken_row.pk]}

            sync_feature_flag_replicas.apply(
                args=retry.value.sig.args, kwargs=retry.value.sig.kwargs, retries=SYNC_REPLICAS_MAX_RETRIES
            ).get()

        broken_row.refresh_from_db()
        assert (broken_row.status, broken_row.last_error) == ("failed", RETRIES_EXHAUSTED_ERROR)
        assert FeatureFlagReplica.objects.unscoped().get(target_team=self.production).status == "synced"
        assert self._replica().name == "Checkout v2"

    def test_encrypted_payloads_reach_the_replica_encrypted(self, _enabled: Any) -> None:
        self._encrypt_source_payload()

        self._patch(self.source, {"replicate_to": [self.production.id]})

        replica = self._replica()
        assert replica.has_encrypted_payloads is True
        assert get_decrypted_flag_payloads(replica.filters["payloads"], should_decrypt=True) == {"true": '"secret"'}
