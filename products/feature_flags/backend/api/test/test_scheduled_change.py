from datetime import UTC, datetime, timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import serializers, status
from rest_framework.response import Response

from posthog.api.test.test_team import create_team
from posthog.constants import AvailableFeature
from posthog.models import User
from posthog.models.organization import OrganizationMembership

from products.access_control.backend.facade.contracts import PropertyAccessLevel
from products.access_control.backend.facade.testing import create_access_control
from products.access_control.backend.models.access_control import AccessControl
from products.approvals.backend.models import ApprovalPolicy, ChangeRequest, ChangeRequestState
from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.models import PropertyDefinition
from products.feature_flags.backend.api.scheduled_change import ScheduledChangeSerializer
from products.feature_flags.backend.api.test.feature_flag_write_test_helpers import (
    SALARY,
    SALARY_CONDITION,
    restrict_properties,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.models.scheduled_change import ScheduledChange


class TestScheduledChange(APIBaseTest):
    def test_can_create_flag_change(self):
        # Create a feature flag to schedule changes for
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="test-flag", name="Test Flag"
        )

        payload = {"field": "active", "value": "false"}

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "id": 6,
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": payload,
                "scheduled_at": "2023-12-08T12:00:00Z",
                "executed_at": None,
                "failure_reason": "",
            },
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert ScheduledChange.objects.filter(id=response_data["id"]).exists()
        assert response_data["model_name"] == "FeatureFlag"
        assert response_data["record_id"] == str(feature_flag.id)
        assert response_data["payload"] == payload
        assert response_data["created_by"]["id"] == self.user.id
        assert response_data["change_request"] is None

    def test_v1_merge_operations_are_rejected_for_a_target_in_another_config_format(self):
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="other-format",
            filters={"version": 2, "return_type": "boolean", "default_value": False, "rules": []},
        )
        base = {"record_id": str(flag.id), "model_name": "FeatureFlag", "scheduled_at": "2030-01-01T00:00:00Z"}

        merges: list[tuple[str, dict]] = [
            ("add_release_condition", {"groups": []}),
            ("update_variants", {"variants": []}),
        ]
        for operation, value in merges:
            response = self.client.post(
                f"/api/projects/{self.team.id}/scheduled_changes/",
                data={**base, "payload": {"operation": operation, "value": value}},
                format="json",
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert (response.json()["code"], response.json()["attr"]) == ("unsupported_config_version", "payload")
        assert not ScheduledChange.objects.filter(record_id=str(flag.id)).exists()

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={**base, "payload": {"operation": "update_status", "value": True}},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        schedule_url = f"/api/projects/{self.team.id}/scheduled_changes/{response.json()['id']}/"

        response = self.client.patch(schedule_url, data={"scheduled_at": "2030-02-01T00:00:00Z"}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()

        response = self.client.patch(
            schedule_url,
            data={"payload": {"operation": "add_release_condition", "value": {"groups": []}}},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "unsupported_config_version"

    @parameterized.expand([("approvals_disabled", False), ("approvals_enabled", True)])
    def test_a_v1_target_leaves_a_payload_that_is_not_an_object_to_the_applier(self, _name, approvals_enabled):
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="v1", filters={"groups": [{"properties": []}]}
        )

        with patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=approvals_enabled):
            response = self.client.post(
                f"/api/projects/{self.team.id}/scheduled_changes/",
                data={
                    "record_id": str(flag.id),
                    "model_name": "FeatureFlag",
                    "scheduled_at": "2030-01-01T00:00:00Z",
                    "payload": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand([("approvals_disabled", False), ("approvals_enabled", True)])
    def test_resending_a_payload_that_no_longer_merges_into_the_flag_is_refused(self, _name, approvals_enabled):
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="v1", filters={"groups": []})
        payload = {"operation": "add_release_condition", "value": {"groups": [{"properties": []}]}}
        scheduled_at = timezone.now() + timedelta(days=1)
        scheduled = ScheduledChange.objects.create(
            team=self.team,
            record_id=str(flag.id),
            model_name="FeatureFlag",
            payload=payload,
            scheduled_at=scheduled_at,
            created_by=self.user,
        )
        flag.filters = {"groups": None}
        flag.save()

        with patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=approvals_enabled):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/scheduled_changes/{scheduled.id}/",
                {"payload": payload, "scheduled_at": (scheduled_at + timedelta(hours=1)).isoformat()},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "schedule_cannot_apply"
        scheduled.refresh_from_db()
        assert scheduled.scheduled_at == scheduled_at

    def test_cannot_create_scheduled_change_without_feature_flag_edit_permission(self):
        """Test that users without edit permissions cannot create scheduled changes for feature flags"""
        # Create a feature flag
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="test-flag", name="Test Flag"
        )

        payload = {"operation": "update_status", "value": False}

        # Mock the permission check to return False
        with patch(
            "products.feature_flags.backend.api.scheduled_change.CanEditFeatureFlag.has_object_permission",
            return_value=False,
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/scheduled_changes/",
                data={
                    "record_id": str(feature_flag.id),
                    "model_name": "FeatureFlag",
                    "payload": payload,
                    "scheduled_at": "2023-12-08T12:00:00Z",
                },
            )

        response_data = response.json()

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "You don't have edit permissions for this feature flag" in str(response_data)
        assert not ScheduledChange.objects.filter(record_id=str(feature_flag.id)).exists()

    def test_can_create_scheduled_change_with_feature_flag_edit_permission(self):
        """Test that users with edit permissions can create scheduled changes for feature flags"""
        # Create a feature flag
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="test-flag", name="Test Flag"
        )

        payload = {"operation": "update_status", "value": False}

        # Mock the permission check to return True
        with patch(
            "products.feature_flags.backend.api.scheduled_change.CanEditFeatureFlag.has_object_permission",
            return_value=True,
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/scheduled_changes/",
                data={
                    "record_id": str(feature_flag.id),
                    "model_name": "FeatureFlag",
                    "payload": payload,
                    "scheduled_at": "2023-12-08T12:00:00Z",
                },
            )

        response_data = response.json()

        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert ScheduledChange.objects.filter(record_id=str(feature_flag.id)).exists()
        assert response_data["model_name"] == "FeatureFlag"
        assert response_data["record_id"] == str(feature_flag.id)

    def test_cannot_create_scheduled_change_for_nonexistent_feature_flag(self):
        """Test that scheduled changes cannot be created for non-existent feature flags"""
        payload = {"operation": "update_status", "value": False}

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": "999999",  # Non-existent feature flag ID
                "model_name": "FeatureFlag",
                "payload": payload,
                "scheduled_at": "2023-12-08T12:00:00Z",
            },
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Feature flag not found" in str(response_data)
        assert not ScheduledChange.objects.filter(record_id="999999").exists()

    def test_cannot_create_scheduled_change_for_non_numeric_record_id(self):
        """A non-numeric record_id is rejected with a 400, not a 500 from the int cast."""
        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": "not-a-number",
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": False},
                "scheduled_at": "2023-12-08T12:00:00Z",
            },
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Feature flag not found" in str(response_data)
        assert not ScheduledChange.objects.filter(record_id="not-a-number").exists()

    def test_create_canonicalizes_non_canonical_record_id(self):
        """A padded record_id (e.g. leading zeros) resolves to the same flag but must be stored canonically,
        so the viewset's str-equality per-flag access filter keeps matching it."""
        feature_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="canon", name="Canon")

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": f"000{feature_flag.id}",
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": False},
                "scheduled_at": "2023-12-08T12:00:00Z",
            },
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["record_id"] == str(feature_flag.id)
        assert ScheduledChange.objects.get(id=response_data["id"]).record_id == str(feature_flag.id)

    def test_update_canonicalizes_non_canonical_record_id(self):
        """A legacy schedule whose stored record_id has leading zeros is canonicalized on update,
        so the viewset's str-equality per-flag access filter keeps matching it."""
        feature_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="update-canon", name="UC")
        change = ScheduledChange.objects.create(
            team=self.team,
            record_id=f"000{feature_flag.id}",
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at=datetime(2023, 12, 8, 12, 0, 0, tzinfo=UTC),
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/scheduled_changes/{change.id}/",
            data={"scheduled_at": "2023-12-09T12:00:00Z"},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        change.refresh_from_db()
        assert change.record_id == str(feature_flag.id)

    def test_recurring_schedule_requires_interval(self):
        """Test that recurring schedules require a recurrence_interval"""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="recurring-test-flag", name="Recurring Test Flag"
        )

        payload = {"operation": "update_status", "value": True}

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": payload,
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": True,
                # Missing recurrence_interval
            },
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "recurrence_interval" in str(response_data)
        assert "required when is_recurring is true" in str(response_data)

    @parameterized.expand(
        [
            (
                "update_status_allowed",
                "update_status",
                False,
                "daily",
                status.HTTP_201_CREATED,
            ),
            (
                "update_variants_allowed",
                "update_variants",
                {"variants": [{"key": "control", "rollout_percentage": 100}], "payloads": {}},
                "weekly",
                status.HTTP_201_CREATED,
            ),
            (
                "add_release_condition_blocked",
                "add_release_condition",
                {"groups": [{"properties": [], "rollout_percentage": 100}]},
                "daily",
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_recurring_schedule_operation_validation(self, _name, operation, value, interval, expected_status):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="recurring-op-flag", name="Recurring Op Flag"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": operation, "value": value},
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": True,
                "recurrence_interval": interval,
            },
        )

        response_data = response.json()
        assert response.status_code == expected_status, response_data

        if expected_status == status.HTTP_201_CREATED:
            assert response_data["is_recurring"] is True
            assert response_data["recurrence_interval"] == interval
        else:
            assert "not supported for add_release_condition" in str(response_data)

    def test_non_recurring_schedule_rejects_interval(self):
        """Test that new non-recurring schedules cannot have recurrence_interval set"""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="non-recurring-flag", name="Non Recurring Flag"
        )

        payload = {"operation": "update_status", "value": True}

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": payload,
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": False,
                "recurrence_interval": "daily",  # Should be rejected
            },
        )

        response_data = response.json()

        # Creating with is_recurring=False and recurrence_interval set is not allowed
        # This prevents accidentally creating "paused" recurring schedules
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "recurrence_interval" in response_data.get("attr", "")

    def test_recurring_schedule_appears_in_list(self):
        """Test that recurring schedules are returned with correct fields in list endpoint"""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="list-recurring-flag", name="List Recurring Flag"
        )

        ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at="2024-01-15T09:00:00Z",
            is_recurring=True,
            recurrence_interval="monthly",
            created_by=self.user,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={"model_name": "FeatureFlag", "record_id": str(feature_flag.id)},
        )

        response_data = response.json()

        assert response.status_code == status.HTTP_200_OK, response_data
        assert response_data["count"] == 1
        result = response_data["results"][0]
        assert result["is_recurring"] is True
        assert result["recurrence_interval"] == "monthly"

    def test_paged_list_walks_every_schedule_in_scheduled_at_order(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="paged-flag", name="Paged Flag"
        )

        def make_schedule(schedule_id: int, scheduled_at: str) -> None:
            ScheduledChange.objects.create(
                id=schedule_id,
                team=self.team,
                record_id=feature_flag.id,
                model_name="FeatureFlag",
                payload={"operation": "update_status", "value": False},
                scheduled_at=scheduled_at,
                created_by=self.user,
            )

        # Insert in the exact reverse of the order the endpoint owes, with explicit descending ids,
        # so neither sort term agrees with insertion order. Dropping scheduled_at reverses the pairs
        # and dropping the id tie-breaker reverses within a pair, so both show up as a bad walk.
        earlier, later = "2024-03-01T09:00:00Z", "2024-03-02T09:00:00Z"
        for schedule_id, scheduled_at in ((9004, later), (9003, later), (9002, earlier), (9001, earlier)):
            make_schedule(schedule_id, scheduled_at)

        paged_ids = []
        for offset in (0, 2):
            response = self.client.get(
                f"/api/projects/{self.team.id}/scheduled_changes/",
                data={"record_id": str(feature_flag.id), "limit": 2, "offset": offset},
            )
            assert response.status_code == status.HTTP_200_OK, response.json()
            paged_ids += [result["id"] for result in response.json()["results"]]

        assert paged_ids == [9001, 9002, 9003, 9004]

    def test_record_ids_returns_the_schedules_of_any_listed_flag(self):
        flag_ids = []
        for key in ("first", "second", "unlisted"):
            flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key=key, name=key)
            ScheduledChange.objects.create(
                team=self.team,
                record_id=flag.id,
                model_name="FeatureFlag",
                payload={"operation": "update_status", "value": True},
                scheduled_at="2024-03-01T09:00:00Z",
                created_by=self.user,
            )
            flag_ids.append(str(flag.id))

        response = self.client.get(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={"record_ids": f"{flag_ids[0]}, {flag_ids[1]}"},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert sorted(result["record_id"] for result in response.json()["results"]) == sorted(flag_ids[:2])

    def test_cannot_update_record_id(self):
        """Updating record_id is rejected to prevent cross-tenant manipulation."""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="immutable-target-flag", name="Immutable Target Flag"
        )
        other_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="other-flag", name="Other Flag"
        )

        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at="2024-01-15T09:00:00Z",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/scheduled_changes/{scheduled_change.id}/",
            data={"record_id": str(other_flag.id)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "Cannot change the target record" in str(response.json())

        scheduled_change.refresh_from_db()
        assert str(scheduled_change.record_id) == str(feature_flag.id)

    def test_cannot_update_model_name_to_invalid_value(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="immutable-model-flag", name="Immutable Model Flag"
        )

        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at="2024-01-15T09:00:00Z",
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/scheduled_changes/{scheduled_change.id}/",
            data={"model_name": "SomeOtherModel"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "model_name" in str(response.json())

        scheduled_change.refresh_from_db()
        assert scheduled_change.model_name == "FeatureFlag"

    def test_validate_rejects_model_name_change_on_update(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="validate-model-flag", name="Validate Model Flag"
        )

        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at="2024-01-15T09:00:00Z",
            created_by=self.user,
        )

        serializer = ScheduledChangeSerializer(instance=scheduled_change)
        with self.assertRaises(serializers.ValidationError) as ctx:
            serializer.validate({"model_name": "SomeFutureModel"})
        assert "Cannot change the model type" in str(ctx.exception)

    def test_cannot_update_record_id_via_put(self):
        feature_flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="put-flag", name="Put Flag")
        other_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="other-put-flag", name="Other Put Flag"
        )

        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at="2024-01-15T09:00:00Z",
            created_by=self.user,
        )

        response = self.client.put(
            f"/api/projects/{self.team.id}/scheduled_changes/{scheduled_change.id}/",
            data={
                "record_id": str(other_flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": False},
                "scheduled_at": "2024-01-15T09:00:00Z",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "Cannot change the target record" in str(response.json())

        scheduled_change.refresh_from_db()
        assert str(scheduled_change.record_id) == str(feature_flag.id)

    def test_can_create_recurring_schedule_with_cron_expression(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="cron-flag", name="Cron Flag"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": True},
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": True,
                "cron_expression": "0 9 * * 1-5",
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        assert response_data["is_recurring"] is True
        assert response_data["cron_expression"] == "0 9 * * 1-5"
        assert response_data["recurrence_interval"] is None

    def test_rejects_both_cron_and_interval(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="both-flag", name="Both Flag"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": True},
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": True,
                "cron_expression": "0 9 * * 1-5",
                "recurrence_interval": "daily",
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "Cannot set both" in str(response_data)

    @parameterized.expand(
        [
            ("wrong_field_count", "not a cron", "5-field"),
            ("six_fields_rejected", "* * * * * *", "5-field"),
            ("invalid_syntax", "99 99 99 99 99", "Invalid cron expression"),
        ]
    )
    def test_rejects_invalid_cron_expression(self, _name, expr, expected_fragment):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="invalid-cron-flag", name="Invalid Cron Flag"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": True},
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": True,
                "cron_expression": expr,
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert expected_fragment in str(response_data)

    def test_non_recurring_rejects_cron_on_create(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="cron-non-recurring-flag", name="Cron Non-recurring Flag"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": True},
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": False,
                "cron_expression": "0 9 * * 1-5",
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "cron_expression" in str(response_data)

    def test_cron_recurring_blocks_add_release_condition(self):
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="cron-arc-flag", name="Cron ARC Flag"
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(feature_flag.id),
                "model_name": "FeatureFlag",
                "payload": {
                    "operation": "add_release_condition",
                    "value": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                },
                "scheduled_at": "2024-01-15T09:00:00Z",
                "is_recurring": True,
                "cron_expression": "0 9 * * 1-5",
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response_data
        assert "not supported for add_release_condition" in str(response_data)

    def test_can_update_other_fields_without_changing_record_id(self):
        """Non-target fields like payload and scheduled_at can still be updated."""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="updatable-flag", name="Updatable Flag"
        )

        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at="2024-01-15T09:00:00Z",
            created_by=self.user,
        )

        with patch(
            "products.feature_flags.backend.api.scheduled_change.CanEditFeatureFlag.has_object_permission",
            return_value=True,
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/scheduled_changes/{scheduled_change.id}/",
                data={"payload": {"operation": "update_status", "value": True}},
            )

        assert response.status_code == status.HTTP_200_OK, response.json()

        scheduled_change.refresh_from_db()
        assert scheduled_change.payload == {"operation": "update_status", "value": True}

    @parameterized.expand(
        [
            ("denied_without_permission", False, status.HTTP_400_BAD_REQUEST, "You don't have edit permissions", False),
            ("allowed_with_permission", True, status.HTTP_200_OK, None, True),
        ]
    )
    def test_patch_respects_feature_flag_edit_permission(
        self, _name, has_permission, expected_status, expected_error_fragment, payload_should_change
    ):
        """PATCH must enforce CanEditFeatureFlag, matching the create-time check."""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key=f"perm-flag-{_name}", name="Perm Flag"
        )

        original_payload = {"operation": "update_status", "value": False}
        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload=original_payload,
            scheduled_at="2024-01-15T09:00:00Z",
            created_by=self.user,
        )

        new_payload = {"operation": "update_status", "value": True}
        with patch(
            "products.feature_flags.backend.api.scheduled_change.CanEditFeatureFlag.has_object_permission",
            return_value=has_permission,
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/scheduled_changes/{scheduled_change.id}/",
                data={"payload": new_payload},
            )

        assert response.status_code == expected_status, response.json()
        if expected_error_fragment:
            assert expected_error_fragment in str(response.json())

        scheduled_change.refresh_from_db()
        assert scheduled_change.payload == (new_payload if payload_should_change else original_payload)

    @parameterized.expand(
        [
            ("reset_executed_at", {"executed_at": None}),
            ("replace_payload", {"payload": {"operation": "update_status", "value": True}}),
            ("reschedule", {"scheduled_at": "2030-01-15T09:00:00Z"}),
        ]
    )
    def test_completed_one_time_scheduled_change_is_immutable(self, _name, patch_body):
        """A one-time schedule that already executed cannot be mutated — blocks replay + privilege escalation."""
        feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key=f"immutable-{_name}", name="Immutable Flag"
        )

        original_executed_at = datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC)
        original_payload = {"operation": "update_status", "value": False}
        original_scheduled_at = datetime(2024, 1, 15, 9, 0, 0, tzinfo=UTC)
        scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=feature_flag.id,
            model_name="FeatureFlag",
            payload=original_payload,
            scheduled_at=original_scheduled_at,
            executed_at=original_executed_at,
            created_by=self.user,
        )

        with patch(
            "products.feature_flags.backend.api.scheduled_change.CanEditFeatureFlag.has_object_permission",
            return_value=True,
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/scheduled_changes/{scheduled_change.id}/",
                data=patch_body,
            )

        # validate() rejects all mutations of a completed one-time schedule.
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "already executed" in str(response.json())

        scheduled_change.refresh_from_db()
        assert scheduled_change.executed_at == original_executed_at, (
            f"executed_at changed to {scheduled_change.executed_at} (status={response.status_code})"
        )
        assert scheduled_change.payload == original_payload, (
            f"payload changed to {scheduled_change.payload} (status={response.status_code})"
        )
        assert scheduled_change.scheduled_at == original_scheduled_at, (
            f"scheduled_at changed to {scheduled_change.scheduled_at} (status={response.status_code})"
        )


class TestScheduledChangeHiddenCohorts(APIBaseTest):
    @override_settings(MAX_FEATURE_FLAG_FILTER_SIZE_BYTES=500)
    def test_schedule_over_the_filter_size_limit_is_refused_before_its_cohorts_are_looked_up(self):
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="scheduled-flag", filters={"groups": []}
        )
        conditions = [{"key": "id", "type": "cohort", "value": cohort_id} for cohort_id in range(1, 51)]

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                f"/api/projects/{self.team.id}/scheduled_changes/",
                {
                    "record_id": str(flag.id),
                    "model_name": "FeatureFlag",
                    "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                    "payload": {
                        "operation": "add_release_condition",
                        "value": {"groups": [{"properties": conditions}]},
                    },
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "exceed maximum size" in response.json()["detail"]
        assert not [query for query in queries.captured_queries if '"posthog_cohort"' in query["sql"]]

    @parameterized.expand(
        [
            ("create_hidden", "create", "hidden", "cohort_access_denied"),
            ("create_viewable", "create", "viewable", None),
            ("replace_payload_hidden", "replace_payload", "hidden", "cohort_access_denied"),
            ("create_missing", "create", "missing", "cohort_does_not_exist"),
            ("create_deleted", "create", "deleted", "cohort_does_not_exist"),
            ("create_hidden_and_missing", "create", "hidden_and_missing", "cohort_access_denied"),
        ]
    )
    def test_member_schedules_a_condition_on_a_cohort(self, _name, action, cohort_state, expected_code):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        # The schedule's creator and the cohort's creator keep access, so other members create both.
        other = User.objects.create_and_join(self.organization, "scheduler@example.com", "password123")
        cohort = Cohort.objects.create(
            team=self.team, name="Private cohort", created_by=other, deleted=cohort_state == "deleted"
        )
        # A later cohort could take an unused id, so the schedule must not treat it as already checked.
        cohort_id = cohort.pk + 1000 if cohort_state == "missing" else cohort.pk
        if cohort_state in ("hidden", "hidden_and_missing"):
            create_access_control(
                team_id=self.team.id,
                resource="cohort",
                resource_id=str(cohort.pk),
                access_level="none",
                organization_member_id=self.organization_membership.id,
            )
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="scheduled-flag", filters={"groups": []}
        )
        properties = [{"key": "id", "type": "cohort", "value": cohort_id}]
        if cohort_state == "hidden_and_missing":
            # No cohort has id 0. The hidden cohort's error wins over the missing one's.
            properties.insert(0, {"key": "id", "type": "cohort", "value": 0})
        cohort_payload = {
            "operation": "add_release_condition",
            "value": {"groups": [{"properties": properties}]},
        }
        url = f"/api/projects/{self.team.id}/scheduled_changes/"
        scheduled_at = timezone.now() + timedelta(days=1)

        if action == "create":
            response = self.client.post(
                url,
                {
                    "record_id": str(flag.id),
                    "model_name": "FeatureFlag",
                    "scheduled_at": scheduled_at.isoformat(),
                    "payload": cohort_payload,
                },
                format="json",
            )
        else:
            schedule = ScheduledChange.objects.create(
                team=self.team,
                record_id=str(flag.id),
                model_name="FeatureFlag",
                payload={"operation": "update_status", "value": True},
                scheduled_at=scheduled_at,
                created_by=other,
            )
            response = self.client.patch(f"{url}{schedule.id}/", {"payload": cohort_payload}, format="json")

        if expected_code is None:
            assert response.status_code == status.HTTP_201_CREATED, response.json()
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["code"] == expected_code
        stored_payloads = list(ScheduledChange.objects.filter(record_id=str(flag.id)).values_list("payload", flat=True))
        assert (cohort_payload in stored_payloads) == (expected_code is None)


class TestScheduledChangeRestrictedProperties(APIBaseTest):
    RESTRICTED_PAYLOAD = {
        "operation": "add_release_condition",
        "value": {"groups": [{"properties": [SALARY_CONDITION], "rollout_percentage": 100}]},
    }

    @parameterized.expand(
        [
            ("create_without_access", "create", None, status.HTTP_400_BAD_REQUEST),
            ("create_with_access", "create", PropertyAccessLevel.READ, status.HTTP_201_CREATED),
            ("replace_payload_without_access", "replace_payload", None, status.HTTP_400_BAD_REQUEST),
            ("replace_payload_with_access", "replace_payload", PropertyAccessLevel.READ, status.HTTP_200_OK),
            ("retime_without_access", "retime", None, status.HTTP_200_OK),
            ("retime_echoing_payload_without_access", "retime_echoing_payload", None, status.HTTP_200_OK),
        ]
    )
    def test_member_schedules_a_condition_on_a_restricted_property(self, _name, action, member, expected_status):
        restrict_properties(self, [SALARY], member=member)
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="scheduled-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        url = f"/api/projects/{self.team.id}/scheduled_changes/"
        scheduled_at = timezone.now() + timedelta(days=1)

        if action == "create":
            response = self.client.post(
                url,
                {
                    "record_id": str(flag.id),
                    "model_name": "FeatureFlag",
                    "scheduled_at": scheduled_at.isoformat(),
                    "payload": self.RESTRICTED_PAYLOAD,
                },
                format="json",
            )
        else:
            scheduler = User.objects.create_and_join(self.organization, "scheduler@example.com", "password123")
            later = (scheduled_at + timedelta(days=1)).isoformat()
            stored_payload, edit = {
                "replace_payload": (
                    {"operation": "update_status", "value": True},
                    {"payload": self.RESTRICTED_PAYLOAD},
                ),
                "retime": (self.RESTRICTED_PAYLOAD, {"scheduled_at": later}),
                "retime_echoing_payload": (
                    self.RESTRICTED_PAYLOAD,
                    {"scheduled_at": later, "payload": self.RESTRICTED_PAYLOAD},
                ),
            }[action]
            schedule = ScheduledChange.objects.create(
                team=self.team,
                record_id=str(flag.id),
                model_name="FeatureFlag",
                payload=stored_payload,
                scheduled_at=scheduled_at,
                created_by=scheduler,
            )
            response = self.client.patch(f"{url}{schedule.id}/", edit, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["code"] == "restricted_property"
        stored_payloads = list(ScheduledChange.objects.filter(record_id=str(flag.id)).values_list("payload", flat=True))
        assert (self.RESTRICTED_PAYLOAD in stored_payloads) == (expected_status != status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            # The merge succeeds once someone gives the flag a list of groups.
            # The schedule would then apply without an access check.
            ("flag_has_null_groups", {"groups": None}, RESTRICTED_PAYLOAD),
            (
                "payload_has_null_groups",
                {"groups": []},
                {"operation": "add_release_condition", "value": {"groups": None}},
            ),
        ]
    )
    def test_schedule_that_cannot_merge_into_the_flag_is_refused(self, _name, filters, payload):
        restrict_properties(self, [SALARY])
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key="scheduled-flag", filters=filters)

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            {
                "record_id": str(flag.id),
                "model_name": "FeatureFlag",
                "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                "payload": payload,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "schedule_cannot_apply"
        assert not ScheduledChange.objects.filter(record_id=str(flag.id)).exists()

    def test_schedule_stores_a_float_property_key_as_the_name_the_access_check_reads(self):
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="scheduled-flag", filters={"groups": []}
        )
        condition = {"key": 1e20, "type": "person", "value": "x", "operator": "exact"}

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            {
                "record_id": str(flag.id),
                "model_name": "FeatureFlag",
                "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                "payload": {"operation": "add_release_condition", "value": {"groups": [{"properties": [condition]}]}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        # Postgres would store the float 1e20 as 100000000000000000000, a name the access check never read.
        stored = ScheduledChange.objects.get(id=response.json()["id"]).payload
        assert stored["value"]["groups"][0]["properties"][0]["key"] == "1e+20"

    def test_member_changes_a_number_key_to_a_restricted_property_name(self):
        restrict_properties(self, [("2.0", PropertyDefinition.Type.PERSON, None)])
        flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="scheduled-flag", filters={"groups": []}
        )
        scheduler = User.objects.create_and_join(self.organization, "scheduler@example.com", "password123")

        def payload(key: float) -> dict:
            condition = {"key": key, "type": "person", "value": "x", "operator": "exact"}
            return {"operation": "add_release_condition", "value": {"groups": [{"properties": [condition]}]}}

        schedule = ScheduledChange.objects.create(
            team=self.team,
            record_id=str(flag.id),
            model_name="FeatureFlag",
            payload=payload(2),
            scheduled_at=timezone.now() + timedelta(days=1),
            created_by=scheduler,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/scheduled_changes/{schedule.id}/", {"payload": payload(2.0)}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "restricted_property"

    @parameterized.expand(
        [
            (
                "keeps_the_stored_conditions",
                {"operation": "update_variants", "value": {"variants": [], "payloads": {}}},
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "turns_it_on",
                {"operation": "update_status", "value": True},
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "turns_it_on_with_a_number",
                {"operation": "update_status", "value": 1},
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "turns_it_off",
                {"operation": "update_status", "value": False},
                status.HTTP_201_CREATED,
            ),
            (
                "adds_a_condition_next_to_them",
                {
                    "operation": "add_release_condition",
                    "value": {"groups": [{"properties": [{"key": "email", "value": "a@example.com"}]}]},
                },
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_member_schedules_a_change_to_a_flag_already_using_a_restricted_property(
        self, _name, payload, expected_status
    ):
        restrict_properties(self, [SALARY])
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="restricted-flag",
            filters={"groups": [{"properties": [SALARY_CONDITION], "rollout_percentage": 100}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            {
                "record_id": str(flag.id),
                "model_name": "FeatureFlag",
                "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                "payload": payload,
            },
            format="json",
        )

        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("turns_it_on", {"operation": "update_status", "value": True}, status.HTTP_400_BAD_REQUEST),
            (
                "adds_a_readable_condition",
                {
                    "operation": "add_release_condition",
                    "value": {"groups": [{"properties": [{"key": "email", "value": "a@example.com"}]}]},
                },
                status.HTTP_400_BAD_REQUEST,
            ),
            ("turns_it_off", {"operation": "update_status", "value": False}, status.HTTP_201_CREATED),
        ]
    )
    def test_member_schedules_a_change_to_a_flag_a_restricted_flag_depends_on(self, _name, payload, expected_status):
        restrict_properties(self, [SALARY])
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="dependency",
            active=False,
            filters={"groups": [{"properties": [], "rollout_percentage": 100}]},
        )
        dependency_condition = {"key": str(flag.id), "type": "flag", "value": "true", "operator": "flag_evaluates_to"}
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="restricted-dependent",
            filters={"groups": [{"properties": [dependency_condition, SALARY_CONDITION], "rollout_percentage": 100}]},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            {
                "record_id": str(flag.id),
                "model_name": "FeatureFlag",
                "scheduled_at": (timezone.now() + timedelta(days=1)).isoformat(),
                "payload": payload,
            },
            format="json",
        )

        assert response.status_code == expected_status, response.json()


class TestScheduledChangeApprovalVisibility(APIBaseTest):
    def _gated_schedule(self, key: str, state: str) -> ScheduledChange:
        flag = FeatureFlag.objects.create(team=self.team, created_by=self.user, key=key, name=key, active=False)
        change_request = ChangeRequest.objects.create(
            team=self.team,
            organization=self.organization,
            action_key="feature_flag.enable",
            resource_type="feature_flag",
            resource_id=str(flag.id),
            intent={},
            intent_display={},
            policy_snapshot={},
            state=state,
            expires_at=timezone.now() + timedelta(days=14),
            created_by=self.user,
        )
        return ScheduledChange.objects.create(
            team=self.team,
            record_id=str(flag.id),
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": True},
            scheduled_at=datetime(2030, 1, 15, 9, 0, 0, tzinfo=UTC),
            created_by=self.user,
            change_request=change_request,
        )

    @patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True)
    def test_gated_create_returns_pending_change_request_summary(self, _mock_enabled):
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.enable",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="gated-create-flag",
            filters={"groups": [{"properties": [], "rollout_percentage": 50}]},
            active=False,
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": True},
                "scheduled_at": "2030-01-15T09:00:00Z",
            },
        )

        response_data = response.json()
        assert response.status_code == status.HTTP_201_CREATED, response_data
        bound = ScheduledChange.objects.get(id=response_data["id"]).change_request
        assert bound is not None
        assert response_data["change_request"] == {"id": str(bound.id), "state": ChangeRequestState.PENDING}

    def test_list_serializes_change_request_states_without_per_row_queries(self):
        self._gated_schedule("gated-0", ChangeRequestState.EXPIRED)
        url = f"/api/projects/{self.team.id}/scheduled_changes/"

        self.client.get(url)  # warm per-session caches so both captures compare like for like
        with CaptureQueriesContext(connection) as one_row:
            assert self.client.get(url).status_code == status.HTTP_200_OK

        self._gated_schedule("gated-1", ChangeRequestState.REJECTED)
        self._gated_schedule("gated-2", ChangeRequestState.PENDING)
        with CaptureQueriesContext(connection) as three_rows:
            response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.json()
        states = {row["change_request"]["state"] for row in response.json()["results"]}
        assert states == {"expired", "rejected", "pending"}
        assert len(three_rows) == len(one_row), (
            f"listing 3 gated schedules ran {len(three_rows)} queries vs {len(one_row)} for 1: "
            "the change_request summary is querying per row instead of using select_related"
        )


class TestScheduledChangePersonalAPIKeyAccess(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="pak-flag", name="PAK Flag"
        )
        self.scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=str(self.feature_flag.id),
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at=datetime(2023, 12, 8, 12, 0, 0, tzinfo=UTC),
            created_by=self.user,
        )

    def _authenticate_with_scopes(self, scopes: list[str]) -> None:
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

    def _write_request(self, action: str):
        base = f"/api/projects/{self.team.id}/scheduled_changes/"
        if action == "create":
            return self.client.post(
                base,
                data={
                    "record_id": str(self.feature_flag.id),
                    "model_name": "FeatureFlag",
                    "payload": {"operation": "update_status", "value": True},
                    "scheduled_at": "2023-12-09T12:00:00Z",
                },
            )
        if action == "update":
            return self.client.patch(
                f"{base}{self.scheduled_change.id}/",
                data={"payload": {"operation": "update_status", "value": True}, "scheduled_at": "2023-12-09T12:00:00Z"},
            )
        if action == "delete":
            return self.client.delete(f"{base}{self.scheduled_change.id}/")
        raise ValueError(f"unknown action: {action}")

    @parameterized.expand(["list", "retrieve"])
    def test_read_succeeds_with_read_scope(self, action: str) -> None:
        self._authenticate_with_scopes(["feature_flag:read"])

        if action == "list":
            response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/")
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert self.scheduled_change.id in [row["id"] for row in response.json()["results"]]
        else:
            response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/{self.scheduled_change.id}/")
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert response.json()["id"] == self.scheduled_change.id

    @parameterized.expand(["list", "retrieve"])
    def test_read_forbidden_with_unrelated_scope(self, action: str) -> None:
        self._authenticate_with_scopes(["dashboard:read"])

        if action == "list":
            url = f"/api/projects/{self.team.id}/scheduled_changes/"
        else:
            url = f"/api/projects/{self.team.id}/scheduled_changes/{self.scheduled_change.id}/"

        response = self.client.get(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    @parameterized.expand(
        [
            ("create", status.HTTP_201_CREATED),
            ("update", status.HTTP_200_OK),
            ("delete", status.HTTP_204_NO_CONTENT),
        ]
    )
    def test_write_succeeds_with_write_scope(self, action: str, expected_status: int) -> None:
        # The key belongs to self.user, who created the flag with no access controls, so the real
        # per-flag CanEditFeatureFlag check passes — exercise it rather than mocking it out.
        self._authenticate_with_scopes(["feature_flag:write"])

        response = self._write_request(action)

        assert response.status_code == expected_status, response.content

    @parameterized.expand(["create", "update", "delete"])
    def test_write_forbidden_with_read_only_scope(self, action: str) -> None:
        self._authenticate_with_scopes(["feature_flag:read"])

        response = self._write_request(action)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        # The forbidden write must not have taken effect.
        if action == "create":
            assert ScheduledChange.objects.filter(team=self.team).count() == 1
        elif action == "update":
            self.scheduled_change.refresh_from_db()
            assert self.scheduled_change.payload == {"operation": "update_status", "value": False}
        else:
            assert ScheduledChange.objects.filter(id=self.scheduled_change.id).exists()

    def test_read_scope_is_team_scoped(self):
        # A schedule under a different team in the same org must not leak through the
        # team-scoped endpoint, even for a key whose user can access both teams.
        other_team = create_team(organization=self.organization)
        other_change = ScheduledChange.objects.create(
            team=other_team,
            record_id="999",
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at=datetime(2023, 12, 8, 12, 0, 0, tzinfo=UTC),
            created_by=self.user,
        )

        self._authenticate_with_scopes(["feature_flag:read"])

        list_response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/")
        assert list_response.status_code == status.HTTP_200_OK, list_response.json()
        ids = [row["id"] for row in list_response.json()["results"]]
        assert other_change.id not in ids

        retrieve_response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/{other_change.id}/")
        assert retrieve_response.status_code == status.HTTP_404_NOT_FOUND, retrieve_response.json()


class TestScheduledChangeAccessControl(APIBaseTest):
    """Scheduled changes inherit the feature_flag resource, so feature-flag access controls gate reads."""

    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.feature_flag = FeatureFlag.objects.create(
            team=self.team, created_by=self.user, key="ac-flag", name="AC Flag"
        )
        self.scheduled_change = ScheduledChange.objects.create(
            team=self.team,
            record_id=str(self.feature_flag.id),
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at=datetime(2023, 12, 8, 12, 0, 0, tzinfo=UTC),
            created_by=self.user,
        )

    def _put_global_access_control(self, data: dict[str, str] | None = None) -> Response:
        payload = {"access_level": "editor"}
        if data:
            payload.update(data)
        return self.client.put("/api/projects/@current/resource_access_controls", payload)

    def _org_membership(self, level: OrganizationMembership.Level = OrganizationMembership.Level.ADMIN) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()

    def test_member_with_default_access_can_read(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)

        response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/")

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_member_blocked_when_feature_flag_resource_denied(self):
        # An admin removes feature_flag access org-wide; scheduled changes follow the same resource.
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_global_access_control({"resource": "feature_flag", "access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        list_response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/")
        assert list_response.status_code == status.HTTP_403_FORBIDDEN, list_response.json()

        retrieve_response = self.client.get(
            f"/api/projects/{self.team.id}/scheduled_changes/{self.scheduled_change.id}/"
        )
        assert retrieve_response.status_code == status.HTTP_403_FORBIDDEN, retrieve_response.json()

    def _make_schedule_for_flag(self, key: str) -> tuple[FeatureFlag, ScheduledChange]:
        # Owned by another user so the requesting user isn't the flag creator (creators bypass
        # object-level access controls).
        flag_owner = User.objects.create_and_join(self.organization, f"{key}-owner@example.com", "password123")
        flag = FeatureFlag.objects.create(team=self.team, created_by=flag_owner, key=key, name=key)
        change = ScheduledChange.objects.create(
            team=self.team,
            record_id=str(flag.id),
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at=datetime(2023, 12, 8, 12, 0, 0, tzinfo=UTC),
            created_by=self.user,
        )
        return flag, change

    def _set_flag_access(self, flag: FeatureFlag, access_level: str) -> None:
        AccessControl.objects.create(
            team=self.team,
            resource="feature_flag",
            resource_id=str(flag.id),
            access_level=access_level,
            organization_member=self.organization_membership,
        )

    def test_per_flag_denial_hides_schedule_from_reads(self):
        # The target flag lives in record_id, so per-flag access must be enforced on reads.
        _, denied_change = self._make_schedule_for_flag("denied-flag")
        self._set_flag_access(FeatureFlag.objects.get(id=denied_change.record_id), "none")
        self._org_membership(OrganizationMembership.Level.MEMBER)

        list_response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/")
        assert list_response.status_code == status.HTTP_200_OK, list_response.json()
        ids = [row["id"] for row in list_response.json()["results"]]
        assert denied_change.id not in ids
        # A schedule for an accessible flag is still returned.
        assert self.scheduled_change.id in ids

        retrieve_response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/{denied_change.id}/")
        assert retrieve_response.status_code == status.HTTP_404_NOT_FOUND, retrieve_response.json()

    def test_per_flag_denial_blocks_delete(self):
        _, denied_change = self._make_schedule_for_flag("denied-delete-flag")
        self._set_flag_access(FeatureFlag.objects.get(id=denied_change.record_id), "none")
        self._org_membership(OrganizationMembership.Level.MEMBER)

        response = self.client.delete(f"/api/projects/{self.team.id}/scheduled_changes/{denied_change.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert ScheduledChange.objects.filter(id=denied_change.id).exists()

    def test_viewer_only_member_can_read_but_not_delete_schedule(self):
        flag, viewer_change = self._make_schedule_for_flag("viewer-flag")
        self._set_flag_access(flag, "viewer")
        self._org_membership(OrganizationMembership.Level.MEMBER)

        retrieve_response = self.client.get(f"/api/projects/{self.team.id}/scheduled_changes/{viewer_change.id}/")
        assert retrieve_response.status_code == status.HTTP_200_OK, retrieve_response.json()

        delete_response = self.client.delete(f"/api/projects/{self.team.id}/scheduled_changes/{viewer_change.id}/")
        assert delete_response.status_code == status.HTTP_403_FORBIDDEN, delete_response.content
        assert ScheduledChange.objects.filter(id=viewer_change.id).exists()

    def test_delete_orphaned_schedule_when_flag_deleted(self):
        # The target flag has been hard-deleted, so the edit check can't resolve it; the orphaned
        # schedule must still be deletable for team-scoped cleanup.
        _, orphaned_change = self._make_schedule_for_flag("orphan-flag")
        FeatureFlag.objects.filter(id=orphaned_change.record_id).delete()
        self._org_membership(OrganizationMembership.Level.MEMBER)

        response = self.client.delete(f"/api/projects/{self.team.id}/scheduled_changes/{orphaned_change.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert not ScheduledChange.objects.filter(id=orphaned_change.id).exists()

    def test_delete_schedule_with_non_numeric_record_id(self):
        # The edit check's int cast raises ValueError for a non-numeric record_id; like the deleted-flag
        # case it has no flag-level permission to enforce, so the schedule must still be deletable.
        change = ScheduledChange.objects.create(
            team=self.team,
            record_id="not-a-number",
            model_name="FeatureFlag",
            payload={"operation": "update_status", "value": False},
            scheduled_at=datetime(2023, 12, 8, 12, 0, 0, tzinfo=UTC),
            created_by=self.user,
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        response = self.client.delete(f"/api/projects/{self.team.id}/scheduled_changes/{change.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert not ScheduledChange.objects.filter(id=change.id).exists()

    def test_create_requires_resource_write_despite_object_editor_grant(self):
        # Create is gated at the resource level: AccessControlPermission denies `create` before the
        # per-object fallback that read/update/delete fall through to. So a member whose feature_flag
        # resource access is below editor cannot schedule a new change even with an object-level editor
        # grant on the flag — stricter than editing the flag directly. Pinned here so it can't regress
        # silently; the serializer's per-flag check never runs because the 403 fires first.
        flag_owner = User.objects.create_and_join(self.organization, "obj-grant-owner@example.com", "password123")
        flag = FeatureFlag.objects.create(team=self.team, created_by=flag_owner, key="object-grant-flag", name="OG")

        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_global_access_control({"resource": "feature_flag", "access_level": "viewer"}).status_code
            == status.HTTP_200_OK
        )
        self._set_flag_access(flag, "editor")
        self._org_membership(OrganizationMembership.Level.MEMBER)

        response = self.client.post(
            f"/api/projects/{self.team.id}/scheduled_changes/",
            data={
                "record_id": str(flag.id),
                "model_name": "FeatureFlag",
                "payload": {"operation": "update_status", "value": True},
                "scheduled_at": "2023-12-09T12:00:00Z",
            },
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert not ScheduledChange.objects.filter(record_id=str(flag.id)).exists()
