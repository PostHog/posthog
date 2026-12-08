from copy import deepcopy
from typing import Any
from uuid import UUID

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.api.utils import ServiceRequest
from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog

from products.approvals.backend.exceptions import ApprovalRequired
from products.approvals.backend.models import ApprovalPolicy, ChangeRequest
from products.experiments.backend.facade.testing import create_experiment
from products.feature_flags.backend.encrypted_flag_payloads import REDACTED_PAYLOAD_VALUE, flag_payload_codec
from products.feature_flags.backend.facade.api import (
    _redact_unchanged_encrypted_payloads,
    _roll_out_variant,
    archive_flag,
    clear_feature_enrollment,
    create_flag,
    flag_disable_requires_approval,
    set_flag_active,
    ship_variant,
    update_flag,
)
from products.feature_flags.backend.facade.config import ConfigFormatError
from products.feature_flags.backend.facade.filters import (
    _leads_with_unconditional_rollout,
    group_cohort_restriction_blocker,
    groups_carry_restriction_marker,
    reachable_conditions,
    replace_release_conditions,
    replace_variant_distribution,
    restrict_groups_to_cohort,
    roll_out_to_everyone,
    set_feature_enrollment,
    set_holdout,
    set_release_condition_rollout,
    stored_payloads,
    strip_group_cohort_restriction,
    without_payloads,
)
from products.feature_flags.backend.facade.rules import (
    ExperimentRuleConfig,
    ExperimentRuleError,
    ExperimentRuleNotFoundError,
    ExperimentRuleTypeError,
    HoldoutRef,
    experiment_rule_from_filters,
    experiment_rule_from_snapshot,
    experiment_rule_ids,
    experiment_rule_snapshot,
    same_rule_assignment,
    same_rule_id,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag, build_scheduled_change_serializer_data


class TestFeatureFlagFacadeGatedWrites(APIBaseTest):
    @parameterized.expand([("user", False), ("system", True)])
    def test_stored_v2_config_can_only_be_disabled_with_its_row_version(self, _name: str, system: bool) -> None:
        filters = {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}
        flag = self._create_flag(filters=filters)
        user = None if system else self.user
        with self.assertRaises(ValidationError) as exc:
            update_flag(flag, {"active": False}, team=self.team, user=user)
        assert exc.exception.get_codes() == {"version": "required"}
        flag.refresh_from_db()
        assert (flag.active, flag.version) == (True, 1)
        update_flag(flag, {"version": 1, "active": False}, team=self.team, user=user)
        flag.refresh_from_db()
        assert (flag.active, flag.version, flag.filters) == (False, 2, filters)

    def _create_flag(self, *, active: bool = True, filters: dict | None = None) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="facade-gated-flag",
            active=active,
            filters=filters if filters is not None else {"groups": [{"properties": [], "rollout_percentage": 100}]},
        )

    def test_archive_active_flag_with_disable_succeeds(self):
        flag = self._create_flag(active=True)

        archive_flag(flag, team=self.team, user=self.user, disable_if_active=True)

        flag.refresh_from_db()
        assert flag.archived is True
        assert flag.active is False

    @parameterized.expand(
        [
            ("no_policy", False, False, None, False),
            ("flag_policy_on_a_standalone_flag", False, False, "feature_flag.disable", True),
            ("flag_policy_on_an_experiment_flag_before_scoping", True, False, "feature_flag.disable", True),
            ("pause_policy_on_an_experiment_flag_after_scoping", True, True, "experiment.pause", True),
            ("flag_policy_on_an_experiment_flag_after_scoping", True, True, "feature_flag.disable", False),
        ]
    )
    def test_flag_disable_requires_approval_reads_the_governing_policy(
        self, _name: str, owned_by_experiment: bool, scoped_by_owner: bool, action_key: str | None, expected: bool
    ) -> None:
        flag = self._create_flag(active=True)
        if owned_by_experiment:
            create_experiment(team_id=self.team.id, feature_flag_id=flag.id, name="Owner")
        if action_key is not None:
            ApprovalPolicy.objects.create(
                organization=self.organization,
                team=self.team,
                action_key=action_key,
                conditions={},
                approver_config={"quorum": 1, "users": [self.user.id]},
                created_by=self.user,
            )

        with patch("products.approvals.backend.coverage.scope_by_owner_enabled", return_value=scoped_by_owner):
            assert flag_disable_requires_approval(flag.id, team=self.team) is expected

    def test_archive_active_flag_without_disable_is_rejected(self):
        flag = self._create_flag(active=True)

        with self.assertRaises(ValidationError):
            archive_flag(flag, team=self.team, user=self.user)

        flag.refresh_from_db()
        assert flag.archived is False
        assert flag.active is True

    def test_ship_variant_without_base_filters_uses_flag_filters(self):
        flag = self._create_flag(
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                    ]
                },
            }
        )

        ship_variant(flag, "test", team=self.team, user=self.user)

        flag.refresh_from_db()
        variants = flag.filters["multivariate"]["variants"]
        assert {v["key"]: v["rollout_percentage"] for v in variants} == {"control": 0, "test": 100}
        # Default mode: no catch-all prepended, the existing release condition is preserved
        assert len(flag.filters["groups"]) == 1
        assert flag.filters["groups"][0]["rollout_percentage"] == 100

    @patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True)
    def test_archive_with_disable_honors_disable_approval_policy(self, _mock_enabled):
        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.disable",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )
        flag = self._create_flag(active=True)

        with self.assertRaises(ApprovalRequired):
            archive_flag(flag, team=self.team, user=self.user, disable_if_active=True)

        flag.refresh_from_db()
        assert flag.archived is False
        assert flag.active is True

    @patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True)
    def test_gated_update_change_request_records_patch_and_resource_id(self, _mock_enabled):
        # resource_id extraction skips POST requests, and applying an approved change
        # replays with the stored http_method — a shim reporting POST would break
        # duplicate detection and re-run create-only validation on apply.
        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.disable",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )
        flag = self._create_flag(active=True)

        with self.assertRaises(ApprovalRequired):
            set_flag_active(flag, False, team=self.team, user=self.user)

        change_request = ChangeRequest.objects.get(team=self.team)
        assert change_request.intent["http_method"] == "PATCH"
        assert change_request.resource_id == str(flag.id)

    def test_update_does_not_resurrect_a_flag_deleted_after_it_was_read(self):
        # A bulk delete leaves `version` untouched, so the version check cannot see it. The write
        # has to apply this request to the locked row, which still carries the delete.
        flag = self._create_flag()
        stale = FeatureFlag.objects.get(pk=flag.pk)
        FeatureFlag.objects.filter(pk=flag.pk).update(deleted=True)

        update_flag(stale, {"name": "renamed"}, team=self.team, user=self.user)

        refreshed = FeatureFlag.objects_including_soft_deleted.get(pk=flag.pk)
        assert refreshed.deleted is True
        assert refreshed.name == "renamed"

    def test_update_leaves_the_instance_it_was_given_current(self):
        # The write applies to the row read under the lock, not to the object the caller passed.
        # Callers keep their own reference and re-serialize it, so it has to come back carrying
        # what was written rather than what the write replaced.
        flag = self._create_flag()

        update_flag(
            flag,
            {"name": "renamed", "filters": {"groups": [{"properties": [], "rollout_percentage": 40}]}},
            team=self.team,
            user=self.user,
        )

        assert flag.name == "renamed"
        assert flag.filters["groups"][0]["rollout_percentage"] == 40

    def test_system_create_logs_system_activity(self):
        with self.captureOnCommitCallbacks(execute=True):
            flag = create_flag(
                {
                    "key": "system-created-flag",
                    "name": "System created",
                    "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]},
                },
                team=self.team,
                user=None,
            )

        assert flag.created_by is None
        assert flag.last_modified_by is None
        log = ActivityLog.objects.get(scope="FeatureFlag", item_id=str(flag.id), activity="created")
        assert log.is_system is True
        assert log.user is None

    def test_system_update_logs_system_activity(self):
        flag = self._create_flag(active=True)

        with self.captureOnCommitCallbacks(execute=True):
            update_flag(
                flag,
                {"filters": {"groups": [{"properties": [], "rollout_percentage": 55}]}},
                team=self.team,
                user=None,
            )

        flag.refresh_from_db()
        assert flag.filters["groups"][0]["rollout_percentage"] == 55
        assert flag.last_modified_by is None
        log = ActivityLog.objects.get(scope="FeatureFlag", item_id=str(flag.id), activity="updated")
        assert log.is_system is True
        assert log.user is None

    @patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True)
    def test_system_write_never_raises_approval_required(self, _mock_enabled):
        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.disable",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )
        flag = self._create_flag(active=True)

        set_flag_active(flag, False, team=self.team, user=None)

        flag.refresh_from_db()
        assert flag.active is False
        assert not ChangeRequest.objects.filter(team=self.team).exists()

    @parameterized.expand(["system_write", "supplied_shim_request"])
    def test_shim_request_update_allows_empty_groups(self, mode):
        # The shim must report PATCH: with POST, create-only validation rejects empty
        # groups and early access demotion/deletion 400s instead of clearing enrollment.
        # Caller-built shims (experiments service) default to POST and must be normalized too.
        flag = self._create_flag(filters={"groups": [], "feature_enrollment": True})
        user = None if mode == "system_write" else self.user
        request = None if mode == "system_write" else ServiceRequest(self.user)

        update_flag(
            flag,
            {"filters": set_feature_enrollment(flag.get_filters(), None)},
            team=self.team,
            user=user,
            request=request,
        )

        flag.refresh_from_db()
        assert flag.filters["feature_enrollment"] is None
        assert flag.filters["groups"] == []

    def test_update_preserves_encrypted_payloads_carried_from_stored_filters(self):
        # Callers carry filters over from get_filters(), where encrypted payloads are
        # ciphertext: without redaction the serializer 400s on it as invalid JSON (or
        # would re-encrypt it), blocking early access demotion/deletion on such flags.
        token = flag_payload_codec().encrypt(b'{"config": 1}').decode("utf-8")
        flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="facade-encrypted-flag",
            is_remote_configuration=True,
            has_encrypted_payloads=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": token},
                "feature_enrollment": True,
            },
        )

        updated = update_flag(
            flag,
            {"filters": set_feature_enrollment(flag.get_filters(), None)},
            team=self.team,
            user=None,
        )
        # Reusing the returned instance for a further write must not persist the
        # serializer's in-memory redaction placeholder over the stored ciphertext.
        set_flag_active(updated, False, team=self.team, user=None)

        flag.refresh_from_db()
        assert flag.filters["feature_enrollment"] is None
        assert flag.filters["payloads"]["true"] == token
        assert flag.active is False

    def test_system_write_rejects_user_bearing_request(self):
        flag = self._create_flag(active=True)

        with self.assertRaises(ValueError):
            update_flag(flag, {"active": False}, team=self.team, user=None, request=ServiceRequest(self.user))

        flag.refresh_from_db()
        assert flag.active is True


class TestRedactUnchangedEncryptedPayloads:
    def test_only_redacts_byte_identical_stored_values(self):
        flag = FeatureFlag(
            has_encrypted_payloads=True,
            filters={"payloads": {"same": "CIPHER", "changed": "OLD"}},
        )

        out = _redact_unchanged_encrypted_payloads(
            flag, {"filters": {"payloads": {"same": "CIPHER", "changed": "NEW", "fresh": "PLAIN"}}}
        )

        assert out["filters"]["payloads"] == {
            "same": REDACTED_PAYLOAD_VALUE,
            "changed": "NEW",
            "fresh": "PLAIN",
        }


class TestRollOutVariant:
    def test_transform_filters_default_preserves_groups(self):
        current_filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "payloads": {},
            "multivariate": {
                "variants": [
                    {"key": "control", "name": "Control Group", "rollout_percentage": 50},
                    {"key": "test", "name": "Test Variant", "rollout_percentage": 50},
                ]
            },
            "aggregation_group_type_index": None,
        }

        result = _roll_out_variant(current_filters, "test")

        # Variant distribution flipped
        assert result["multivariate"]["variants"] == [
            {"key": "control", "name": "Control Group", "rollout_percentage": 0},
            {"key": "test", "name": "Test Variant", "rollout_percentage": 100},
        ]
        # Groups preserved exactly — no catch-all prepended in default mode
        assert result["groups"] == current_filters["groups"]
        assert result["payloads"] == {}
        assert result["aggregation_group_type_index"] is None

    def test_transform_filters_release_to_everyone_prepends_catch_all(self):
        current_filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "payloads": {},
            "multivariate": {
                "variants": [
                    {"key": "control", "name": "Control Group", "rollout_percentage": 50},
                    {"key": "test", "name": "Test Variant", "rollout_percentage": 50},
                ]
            },
            "aggregation_group_type_index": None,
        }

        result = _roll_out_variant(
            current_filters,
            "test",
            release_to_everyone=True,
            release_condition_description="Rolled out by the caller.",
        )

        assert result["multivariate"]["variants"] == [
            {"key": "control", "name": "Control Group", "rollout_percentage": 0},
            {"key": "test", "name": "Test Variant", "rollout_percentage": 100},
        ]
        assert result["groups"][0] == {
            "properties": [],
            "rollout_percentage": 100,
            "description": "Rolled out by the caller.",
        }
        assert result["groups"][1:] == [{"properties": [], "rollout_percentage": 100}]
        assert result["payloads"] == {}
        assert result["aggregation_group_type_index"] is None

    def test_transform_filters_preserves_holdout(self):
        current_filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 50},
                    {"key": "test", "rollout_percentage": 50},
                ]
            },
            "holdout": {"id": 42, "exclusion_percentage": 5},
        }

        assert _roll_out_variant(current_filters, "test")["holdout"] == {"id": 42, "exclusion_percentage": 5}
        assert _roll_out_variant(current_filters, "test", release_to_everyone=True)["holdout"] == {
            "id": 42,
            "exclusion_percentage": 5,
        }

        del current_filters["holdout"]
        assert "holdout" not in _roll_out_variant(current_filters, "test")

    def test_transform_filters_default_does_not_mutate_input(self):
        """Defensive: ensure the function returns a new groups list without mutating caller's filters."""
        original_groups = [{"properties": [], "rollout_percentage": 50}]
        current_filters = {
            "groups": original_groups,
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 50},
                    {"key": "test", "rollout_percentage": 50},
                ]
            },
        }

        result = _roll_out_variant(current_filters, "test")

        # Caller's list reference is untouched
        assert current_filters["groups"] is original_groups
        # Result's groups equals original by value but is a distinct list object
        assert result["groups"] == original_groups
        assert result["groups"] is not original_groups

    def test_transform_filters_multiple_variants_with_payloads(self):
        current_filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "payloads": {
                "test_1": "{key: 'test_1'}",
                "test_2": "{key: 'test_2'}",
                "test_3": "{key: 'test_3'}",
                "control": "{key: 'control'}",
            },
            "multivariate": {
                "variants": [
                    {"key": "control", "name": "This is control", "rollout_percentage": 25},
                    {"key": "test_1", "name": "This is test_1", "rollout_percentage": 25},
                    {"key": "test_2", "name": "This is test_2", "rollout_percentage": 25},
                    {"key": "test_3", "name": "This is test_3", "rollout_percentage": 25},
                ]
            },
            "aggregation_group_type_index": 1,
        }

        result = _roll_out_variant(current_filters, "control", release_to_everyone=True)

        assert result["multivariate"]["variants"] == [
            {"key": "control", "name": "This is control", "rollout_percentage": 100},
            {"key": "test_1", "name": "This is test_1", "rollout_percentage": 0},
            {"key": "test_2", "name": "This is test_2", "rollout_percentage": 0},
            {"key": "test_3", "name": "This is test_3", "rollout_percentage": 0},
        ]
        # No description on the catch-all when the caller doesn't pass one
        assert result["groups"][0] == {"properties": [], "rollout_percentage": 100}
        assert result["groups"][1:] == [{"properties": [], "rollout_percentage": 100}]
        assert result["payloads"] == current_filters["payloads"]
        assert result["aggregation_group_type_index"] == 1


MARKER_KWARGS = {"marker_key": "restricted", "cohort_key": "restricted_cohort", "marker_note": "Restricted."}


class TestFilterTransforms:
    def test_restrict_then_strip_round_trips(self):
        original = {
            "groups": [
                {"properties": [{"key": "email", "type": "person", "value": "@posthog.com"}], "rollout_percentage": 50},
                {"properties": [], "rollout_percentage": 100, "description": "User prose"},
            ],
            "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
        }
        pristine = deepcopy(original)

        restricted = restrict_groups_to_cohort(original, 42, **MARKER_KWARGS)

        assert all(group["restricted"] is True for group in restricted["groups"])
        assert all(group["restricted_cohort"] == 42 for group in restricted["groups"])
        assert all(group["properties"][-1]["value"] == 42 for group in restricted["groups"])
        assert restricted["groups"][0]["description"] == "Restricted."
        assert restricted["groups"][1]["description"] == "Restricted. User prose"
        assert original == pristine

        stripped, cohort_ids = strip_group_cohort_restriction(restricted, **MARKER_KWARGS)

        # Exact round-trip, including restored absence of the added description key —
        # and the shared cohort id reported once, not per group.
        assert stripped == pristine
        assert cohort_ids == [42]

    def test_strip_leaves_unstamped_groups_and_user_cohort_conditions_untouched(self):
        user_cohort = {"key": "id", "type": "cohort", "value": 7, "operator": "in"}
        filters = {
            "groups": [
                {
                    "properties": [user_cohort, {"key": "id", "type": "cohort", "value": 42, "operator": "in"}],
                    "restricted": True,
                    "restricted_cohort": 42,
                    "description": "Restricted.",
                },
                {"properties": [user_cohort], "rollout_percentage": 100},
            ]
        }

        stripped, cohort_ids = strip_group_cohort_restriction(filters, **MARKER_KWARGS)

        assert cohort_ids == [42]
        assert stripped["groups"][0] == {"properties": [user_cohort]}
        assert stripped["groups"][1] == filters["groups"][1]

    @parameterized.expand(
        [
            ("all_stamped", [{"restricted": True}, {"restricted": True}], True),
            ("one_unstamped", [{"restricted": True}, {}], False),
            ("empty_groups", [], False),
        ]
    )
    def test_groups_carry_restriction_marker(self, _name: str, groups: list[dict], expected: bool):
        assert groups_carry_restriction_marker({"groups": groups}, marker_key="restricted") is expected

    @parameterized.expand(
        [
            ("group_aggregation_wins", {"aggregation_group_type_index": 1, "holdout": {"id": 1}}, "group_aggregation"),
            ("holdout", {"holdout_groups": [{}], "groups": [{}]}, "holdout"),
            ("super_groups", {"super_groups": [{}], "groups": [{}]}, "super_groups"),
            ("no_groups", {"groups": []}, "no_groups"),
            ("plain_groups_ok", {"groups": [{"properties": []}]}, None),
        ]
    )
    def test_group_cohort_restriction_blocker(self, _name: str, filters: dict, expected: str | None):
        assert group_cohort_restriction_blocker(filters) == expected

    @parameterized.expand(
        [
            ("write", 7, 10, {"id": 7, "exclusion_percentage": 10}),
            ("clear_both_missing", None, None, None),
            ("clear_missing_id", None, 10, None),
            ("clear_missing_exclusion", 7, None, None),
        ]
    )
    def test_set_holdout(
        self, _name: str, holdout_id: int | None, exclusion_percentage: float | None, expected: dict | None
    ):
        filters = {"groups": [{"properties": []}], "holdout": {"id": 1, "exclusion_percentage": 5}}

        result = set_holdout(filters, holdout_id=holdout_id, exclusion_percentage=exclusion_percentage)

        assert result == {"groups": [{"properties": []}], "holdout": expected}
        assert filters["holdout"] == {"id": 1, "exclusion_percentage": 5}


class TestReplaceVariantDistribution:
    def test_rebuilds_variants_preserving_everything_else(self):
        current_filters = {
            "groups": [
                {
                    "properties": [
                        {"key": "email", "type": "person", "value": "@posthog.com", "operator": "icontains"}
                    ],
                    "rollout_percentage": 50,
                    "variant": "test",
                }
            ],
            "payloads": {"test": '{"color": "blue"}'},
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 50},
                    {"key": "test", "rollout_percentage": 50},
                ]
            },
            "aggregation_group_type_index": None,
            "holdout": None,
        }
        new_variants = [
            {"key": "control", "rollout_percentage": 30},
            {"key": "test", "rollout_percentage": 70},
        ]

        result = replace_variant_distribution(current_filters, new_variants)

        assert result["multivariate"] == {"variants": new_variants}
        assert {k: v for k, v in result.items() if k != "multivariate"} == {
            k: v for k, v in current_filters.items() if k != "multivariate"
        }

    def test_does_not_alias_input(self):
        current_filters: dict[str, Any] = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
        }
        new_variants = [{"key": "control", "rollout_percentage": 100}]

        result = replace_variant_distribution(current_filters, new_variants)
        result["multivariate"]["variants"][0]["rollout_percentage"] = 0

        assert new_variants == [{"key": "control", "rollout_percentage": 100}]
        assert current_filters["multivariate"]["variants"][0]["rollout_percentage"] == 100


class TestEarlyAccessFeatureSystemWrites(APIBaseTest):
    # Early access destroy/deactivate clear the linked flag's enrollment as facade system
    # writes, so they must succeed untouched by any enabled flag approval policy.
    @parameterized.expand(
        [
            ("destroy", "delete", status.HTTP_204_NO_CONTENT, False),
            ("demote_to_concept", "patch", status.HTTP_200_OK, False),
            ("destroy_with_invalid_stored_filters", "delete", status.HTTP_204_NO_CONTENT, True),
            ("demote_with_invalid_stored_filters", "patch", status.HTTP_200_OK, True),
        ]
    )
    @patch("products.approvals.backend.decorators._is_approvals_enabled", return_value=True)
    def test_destroy_and_demote_never_require_approval(
        self, _name, method, expected_status, invalid_stored_filters, _mock_enabled
    ):
        response = self.client.post(
            f"/api/projects/{self.team.id}/early_access_feature/",
            data={"name": "Gated feature", "stage": "beta"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        feature_id = response.json()["id"]
        flag = FeatureFlag.objects.get(team=self.team, key="gated-feature")
        if invalid_stored_filters:
            # The person property carries no "key" on purpose: that is what fails validation and
            # drives cleanup onto the raw fallback. Adding one turns these into gated-write cases.
            FeatureFlag.objects.filter(pk=flag.pk).update(
                filters={
                    "groups": [{"properties": [{"value": "ok", "type": "person"}], "rollout_percentage": 100}],
                    "feature_enrollment": True,
                }
            )
            flag.refresh_from_db()
        assert flag.has_feature_enrollment

        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.update",
            conditions={},
            approver_config={"quorum": 1, "users": [self.user.id]},
            created_by=self.user,
        )

        url = f"/api/projects/{self.team.id}/early_access_feature/{feature_id}"
        if method == "delete":
            response = self.client.delete(f"{url}/")
        else:
            response = self.client.patch(url, data={"stage": "concept"}, format="json")

        assert response.status_code == expected_status
        # Re-fetch instead of refresh_from_db: mypy narrows the earlier truthy assert on
        # this property to Literal[True], making a `not` re-assert unreachable.
        flag = FeatureFlag.objects.get(pk=flag.pk)
        assert not flag.has_feature_enrollment
        assert not ChangeRequest.objects.filter(team=self.team).exists()

    def test_enrollment_clears_on_a_soft_deleted_flag(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/early_access_feature/",
            data={"name": "Trashed feature", "stage": "beta"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        feature_id = response.json()["id"]
        flag = FeatureFlag.objects.get(team=self.team, key="trashed-feature")
        assert flag.has_feature_enrollment
        FeatureFlag.objects.filter(pk=flag.pk).update(deleted=True)

        response = self.client.delete(f"/api/projects/{self.team.id}/early_access_feature/{feature_id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        flag = FeatureFlag.objects_including_soft_deleted.get(pk=flag.pk)
        assert not flag.has_feature_enrollment


class TestSetFeatureEnrollment:
    @parameterized.expand(
        [
            (
                "enroll_pops_super_groups",
                {
                    "groups": [{"properties": [], "rollout_percentage": 50}],
                    "super_groups": [{"properties": [], "rollout_percentage": 100}],
                    "payloads": {"true": '"p"'},
                },
                True,
                None,
                {
                    "groups": [{"properties": [], "rollout_percentage": 50}],
                    "payloads": {"true": '"p"'},
                    "feature_enrollment": True,
                },
            ),
            (
                "clear_writes_none_marker_not_removal",
                {"groups": [{"properties": [], "rollout_percentage": 50}], "feature_enrollment": True},
                None,
                None,
                {"groups": [{"properties": [], "rollout_percentage": 50}], "feature_enrollment": None},
            ),
            (
                "groups_override_replaces_release_conditions",
                {
                    "groups": [{"properties": [], "rollout_percentage": 0}],
                    "feature_enrollment": True,
                    "super_groups": [],
                },
                None,
                [{"properties": [], "rollout_percentage": 100}],
                {"groups": [{"properties": [], "rollout_percentage": 100}], "feature_enrollment": None},
            ),
        ]
    )
    def test_transform(self, _name, current_filters, enrolled, groups, expected):
        assert set_feature_enrollment(current_filters, enrolled, groups=groups) == expected

    def test_does_not_alias_groups_input(self):
        groups = [{"properties": [], "rollout_percentage": 100}]

        result = set_feature_enrollment({}, None, groups=groups)
        result["groups"][0]["rollout_percentage"] = 0

        assert groups == [{"properties": [], "rollout_percentage": 100}]


class TestReleaseConditionTransforms:
    @parameterized.expand([("first", 0), ("second", 1), ("last", 2)])
    def test_set_release_condition_rollout_changes_only_the_indexed_condition(self, _name, condition_index):
        filters: dict[str, Any] = {
            "groups": [
                {"properties": [{"key": "email", "type": "person"}], "rollout_percentage": 10, "variant": "control"},
                {"properties": [], "rollout_percentage": 20},
                {"properties": [{"key": "$os", "type": "person"}], "rollout_percentage": 30},
            ],
            "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
            "payloads": {"control": "{}"},
            "aggregation_group_type_index": 1,
            "holdout": {"id": 7, "exclusion_percentage": 5},
        }
        original = deepcopy(filters)

        result = set_release_condition_rollout(filters, condition_index, 55)

        assert result["groups"][condition_index]["rollout_percentage"] == 55
        result["groups"][condition_index]["rollout_percentage"] = original["groups"][condition_index][
            "rollout_percentage"
        ]
        assert result == original
        assert filters == original

    @parameterized.expand(
        [
            ("past_the_end", {"groups": [{"properties": [], "rollout_percentage": 10}]}, 1),
            # Python would resolve -1 to the last condition, which is a rule the caller never named.
            ("negative", {"groups": [{"properties": [], "rollout_percentage": 10}]}, -1),
            ("no_conditions", {"groups": []}, 0),
            ("missing_groups_key", {}, 0),
        ]
    )
    def test_set_release_condition_rollout_raises_for_an_index_the_flag_has_no_condition_at(
        self, _name, filters, condition_index
    ):
        with pytest.raises(IndexError):
            set_release_condition_rollout(filters, condition_index, 55)

    def test_roll_out_to_everyone_prepends_a_catch_all_and_preserves_the_rest(self):
        filters: dict[str, Any] = {
            "groups": [{"properties": [{"key": "email", "type": "person"}], "rollout_percentage": 10}],
            "payloads": {"true": '"on"'},
            "aggregation_group_type_index": 1,
            "holdout": {"id": 7, "exclusion_percentage": 5},
            "super_groups": [{"properties": [], "rollout_percentage": 15}],
        }
        original = deepcopy(filters)

        result = roll_out_to_everyone(filters)

        assert result["groups"] == [{"properties": [], "rollout_percentage": 100}, *original["groups"]]
        assert {key: value for key, value in result.items() if key != "groups"} == {
            key: value for key, value in original.items() if key != "groups"
        }
        assert filters == original

    def test_roll_out_to_everyone_gives_the_named_variant_the_whole_distribution(self):
        filters: dict[str, Any] = {
            "groups": [{"properties": [{"key": "email", "type": "person"}], "rollout_percentage": 10}],
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 60, "name": "Control"},
                    {"key": "test", "rollout_percentage": 40},
                ]
            },
            "payloads": {"control": "{}"},
        }
        original = deepcopy(filters)

        result = roll_out_to_everyone(filters, variant_key="test")

        assert result["multivariate"]["variants"] == [
            {"key": "control", "rollout_percentage": 0, "name": "Control"},
            {"key": "test", "rollout_percentage": 100},
        ]
        assert result["groups"] == [{"properties": [], "rollout_percentage": 100}, *original["groups"]]
        assert result["payloads"] == original["payloads"]
        assert filters == original

    @parameterized.expand(
        [
            ("boolean", None),
            ("multivariate", "test"),
        ]
    )
    def test_roll_out_to_everyone_adds_no_second_catch_all(self, _name, variant_key):
        filters: dict[str, Any] = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "multivariate": {
                "variants": [{"key": "control", "rollout_percentage": 0}, {"key": "test", "rollout_percentage": 100}]
            },
        }

        result = roll_out_to_everyone(roll_out_to_everyone(filters, variant_key=variant_key), variant_key=variant_key)

        assert result["groups"] == [{"properties": [], "rollout_percentage": 100}]

    @parameterized.expand(
        [
            ("absent", {"properties": []}),
            ("null", {"properties": [], "rollout_percentage": None}),
        ]
    )
    def test_roll_out_to_everyone_treats_an_implicit_full_rollout_as_a_catch_all(self, _name, leading):
        # The matcher reads an absent or null rollout_percentage as 100, and nothing on the
        # write path fills it in, so a stored flag can lead with either form.
        filters: dict[str, Any] = {"groups": [leading, {"properties": [], "rollout_percentage": 10}]}

        result = roll_out_to_everyone(filters)

        assert result["groups"] == filters["groups"]

    @parameterized.expand(
        [
            ("condition_matches_the_flag", 3, {"aggregation_group_type_index": 3}, 1),
            ("group_condition_on_a_person_flag", None, {"aggregation_group_type_index": 3}, 2),
            ("person_condition_on_a_group_flag", 3, {"aggregation_group_type_index": None}, 2),
            ("condition_omits_the_key_on_a_group_flag", 3, {}, 1),
        ]
    )
    def test_roll_out_to_everyone_prepends_unless_the_leading_condition_covers_the_flag(
        self, _name, flag_aggregation, condition_aggregation, expected_groups
    ):
        # The matcher skips a condition whose group type the evaluation does not supply, so one
        # aggregating differently from the flag serves only part of the population. The schema
        # keeps an absent key distinct from a null one, so a stored condition can carry either,
        # and only the absent form falls back to the flag's own value.
        filters: dict[str, Any] = {"groups": [{"properties": [], "rollout_percentage": 100, **condition_aggregation}]}
        if flag_aggregation is not None:
            filters["aggregation_group_type_index"] = flag_aggregation

        result = roll_out_to_everyone(filters)

        assert len(result["groups"]) == expected_groups
        assert result["groups"][-1] == filters["groups"][0]

    def test_roll_out_to_everyone_replaces_a_leading_condition_that_pins_a_variant(self):
        # A `variant` override at 100% serves that variant to everyone whatever the distribution
        # says, so keeping it would silently ignore the variant the caller asked to roll out.
        filters: dict[str, Any] = {
            "groups": [{"properties": [], "rollout_percentage": 100, "variant": "control"}],
            "multivariate": {
                "variants": [{"key": "control", "rollout_percentage": 100}, {"key": "test", "rollout_percentage": 0}]
            },
        }

        result = roll_out_to_everyone(filters, variant_key="test")

        assert result["groups"][0] == {"properties": [], "rollout_percentage": 100}
        assert result["groups"][1] == {"properties": [], "rollout_percentage": 100, "variant": "control"}

    @parameterized.expand(
        [
            ("unknown_variant", {"multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]}}),
            ("flag_has_no_variants", {"groups": []}),
        ]
    )
    def test_roll_out_to_everyone_raises_for_a_variant_the_flag_does_not_define(self, _name, filters):
        with pytest.raises(ValueError):
            roll_out_to_everyone(filters, variant_key="test")

    def test_replace_release_conditions_swaps_groups_and_preserves_the_rest(self):
        filters: dict[str, Any] = {
            "groups": [{"variant": "", "rollout_percentage": 100, "properties": [{"key": "old", "type": "person"}]}],
            "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
            "payloads": {"control": "{}"},
            "aggregation_group_type_index": 1,
        }
        new_groups: list[dict[str, Any]] = [
            {"variant": "", "rollout_percentage": 100, "properties": [{"key": "new", "type": "person"}]}
        ]

        result = replace_release_conditions(filters, new_groups)

        assert result == {
            "groups": new_groups,
            "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
            "payloads": {"control": "{}"},
            "aggregation_group_type_index": 1,
        }
        assert result["groups"] is not new_groups
        result["groups"][0]["properties"][0]["key"] = "mutated"
        assert new_groups[0]["properties"][0]["key"] == "new"
        assert filters["groups"][0]["properties"][0]["key"] == "old"  # input not mutated


EVERYONE: dict[str, Any] = {"properties": [], "rollout_percentage": 100}
STAFF: dict[str, Any] = {
    "properties": [{"key": "email", "value": "@example.com", "operator": "icontains", "type": "person"}],
    "rollout_percentage": 100,
}


class TestReachableConditions:
    @parameterized.expand(
        [
            ("person_catch_all_ends_the_evaluation", [EVERYONE, STAFF], False, (0,)),
            ("absent_rollout_reads_as_full", [{"properties": []}, STAFF], False, (0,)),
            ("condition_at_zero_serves_nobody", [{**STAFF, "rollout_percentage": 0}, EVERYONE], False, (1,)),
            ("partial_catch_all_continues", [{**EVERYONE, "rollout_percentage": 50}, STAFF], False, (0, 1)),
            ("partial_catch_all_ends_with_early_exit", [{**EVERYONE, "rollout_percentage": 50}, STAFF], True, (0,)),
            ("zero_catch_all_ends_with_early_exit", [{**EVERYONE, "rollout_percentage": 0}, EVERYONE], True, ()),
            (
                "group_catch_all_ends_only_its_group_type",
                [{**EVERYONE, "aggregation_group_type_index": 0}, STAFF],
                False,
                (0, 1),
            ),
            (
                "condition_of_an_ended_group_type_is_skipped",
                [
                    {**EVERYONE, "aggregation_group_type_index": 0},
                    {**EVERYONE, "aggregation_group_type_index": 0},
                    STAFF,
                ],
                False,
                (0, 2),
            ),
        ]
    )
    def test_reachable_conditions(
        self, _name: str, conditions: list[dict[str, Any]], early_exit: bool, expected: tuple[int, ...]
    ) -> None:
        assert reachable_conditions(conditions, flag_aggregation=None, early_exit=early_exit) == expected


class TestExperimentRuleFromFilters:
    @parameterized.expand(
        [
            (
                "full_v1_filters",
                {
                    "groups": [
                        {"properties": [], "rollout_percentage": 40},
                        {"properties": [], "rollout_percentage": 100},
                    ],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                    "aggregation_group_type_index": 2,
                    "holdout": {"id": 7, "exclusion_percentage": 10},
                },
                ExperimentRuleConfig(
                    variants=[
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                    ],
                    rollout_percentage=40,
                    assign_variant_by=2,
                    holdout=HoldoutRef(id=7, exclusion_percentage=10),
                ),
            ),
            (
                "explicit_version_1",
                {
                    "version": 1,
                    "groups": [{"properties": [], "rollout_percentage": 40}],
                    "multivariate": {"variants": [{"key": "control", "rollout_percentage": 100}]},
                },
                ExperimentRuleConfig(
                    variants=[{"key": "control", "rollout_percentage": 100}],
                    rollout_percentage=40,
                    assign_variant_by=None,
                    holdout=None,
                ),
            ),
            (
                "empty_filters",
                {},
                ExperimentRuleConfig(variants=[], rollout_percentage=None, assign_variant_by=None, holdout=None),
            ),
            (
                "group_without_rollout_and_null_holdout",
                {"groups": [{"properties": []}], "holdout": None, "multivariate": {"variants": []}},
                ExperimentRuleConfig(variants=[], rollout_percentage=None, assign_variant_by=None, holdout=None),
            ),
            (
                "holdout_without_id_reads_as_no_holdout",
                {"holdout": {"exclusion_percentage": 10}},
                ExperimentRuleConfig(variants=[], rollout_percentage=None, assign_variant_by=None, holdout=None),
            ),
            (
                "holdout_without_exclusion_percentage",
                {"holdout": {"id": 7}},
                ExperimentRuleConfig(
                    variants=[],
                    rollout_percentage=None,
                    assign_variant_by=None,
                    holdout=HoldoutRef(id=7, exclusion_percentage=None),
                ),
            ),
            (
                "null_multivariate",
                {"multivariate": None},
                ExperimentRuleConfig(variants=[], rollout_percentage=None, assign_variant_by=None, holdout=None),
            ),
            (
                "null_variants",
                {"multivariate": {"variants": None}},
                ExperimentRuleConfig(variants=[], rollout_percentage=None, assign_variant_by=None, holdout=None),
            ),
        ]
    )
    def test_derivation(self, _name, filters, expected):
        assert experiment_rule_from_filters(filters) == expected

    @parameterized.expand(
        [
            ("v2_document", {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}, "v2"),
            (
                "version_string",
                {"version": "1", "groups": [{"properties": [], "rollout_percentage": 40}]},
                "unsupported",
            ),
            (
                "version_boolean",
                {"version": True, "groups": [{"properties": [], "rollout_percentage": 40}]},
                "unsupported",
            ),
            (
                "unknown_future_version",
                {"version": 3, "groups": [{"properties": [], "rollout_percentage": 40}]},
                "unsupported",
            ),
        ]
    )
    def test_non_v1_formats_do_not_enter_the_v1_branch(self, _name, filters, expected_kind):
        with pytest.raises(ConfigFormatError) as exc_info:
            experiment_rule_from_filters(filters)
        assert exc_info.value.config_format.kind == expected_kind


EXPERIMENT_RULE_ID = "d3e4f5a6-b7c8-4d9e-a0f1-2b3c4d5e6f70"
RELEASE_RULE_ID = "3f3b7a9e-8f2e-4f4b-9c7d-2a1e5b6c8d90"


def _v2_document(**experiment_rule_overrides: Any) -> dict[str, Any]:
    return {
        "version": 2,
        "return_type": "string",
        "default_value": "off",
        "aggregation_group_type_index": 1,
        "rules": [
            {"id": RELEASE_RULE_ID, "rule_type": "targeted_release", "targeting": {"properties": []}, "value": "on"},
            {
                "id": EXPERIMENT_RULE_ID,
                "rule_type": "experiment",
                "targeting": {"properties": [{"key": "plan", "type": "person", "value": ["pro"], "operator": "exact"}]},
                "paused": False,
                "rollout_percentage": 80,
                "on_rollout_miss": "continue",
                "assignment_algorithm": "sha1_60_v1",
                "seed": "7c9e6f82-1a2b-4c3d-9e8f-5a6b7c8d9e0f",
                "variants": [
                    {"key": "control", "weight": 33.34, "value": "off"},
                    {"key": "test", "weight": 66.66, "value": "off"},
                ],
                "holdout": {"seed": "holdout-seed", "exclusion_percentage": 5},
                **experiment_rule_overrides,
            },
        ],
    }


def _snapshot(document: dict[str, Any] | None = None, rule_id: str = EXPERIMENT_RULE_ID) -> dict[str, Any]:
    return experiment_rule_snapshot(document or _v2_document(), rule_id, flag_id=7, flag_key="checkout", flag_version=3)


class TestExperimentRuleSnapshot:
    def test_snapshot_holds_the_rule_as_stored_and_the_flag_context(self) -> None:
        document = _v2_document()

        snapshot = _snapshot(document)

        assert snapshot == {
            "flag": {
                "id": 7,
                "key": "checkout",
                "version": 3,
                "return_type": "string",
                "default_value": "off",
                "aggregation_group_type_index": 1,
            },
            "rule": document["rules"][1],
        }
        assert snapshot["rule"] is not document["rules"][1]

    @parameterized.expand([("running", False), ("paused", True)])
    def test_rule_config_reads_weights_as_the_split_the_rule_local_holdout_and_the_pause(
        self, _name: str, paused: bool
    ) -> None:
        assert experiment_rule_from_snapshot(_snapshot(_v2_document(paused=paused))) == ExperimentRuleConfig(
            variants=[
                {"key": "control", "rollout_percentage": 33.34},
                {"key": "test", "rollout_percentage": 66.66},
            ],
            rollout_percentage=80,
            assign_variant_by=1,
            holdout=HoldoutRef(id=None, exclusion_percentage=5),
            rule_id=EXPERIMENT_RULE_ID,
            flag_key="checkout",
            paused=paused,
        )

    def test_rule_ids_lists_the_experiment_rules_only(self) -> None:
        assert experiment_rule_ids(_v2_document()) == [EXPERIMENT_RULE_ID]

    @parameterized.expand(
        [
            ("unknown_rule", "00000000-0000-4000-8000-000000000000", ExperimentRuleNotFoundError),
            ("rule_of_another_type", RELEASE_RULE_ID, ExperimentRuleTypeError),
            ("not_a_uuid", "checkout", ExperimentRuleNotFoundError),
        ]
    )
    def test_snapshot_refuses_a_rule_that_is_not_an_experiment_rule_of_the_document(
        self, _name: str, rule_id: str, error: type[ExperimentRuleError]
    ) -> None:
        with pytest.raises(error):
            _snapshot(rule_id=rule_id)

    @parameterized.expand(
        [
            ("same_rule", {}, True),
            ("changed_variants_and_rollout", {"rollout_percentage": 20, "variants": [{"key": "a", "weight": 1}]}, True),
            ("new_seed", {"seed": "a-new-seed"}, False),
            ("new_holdout_seed", {"holdout": {"seed": "a-new-holdout-seed", "exclusion_percentage": 5}}, False),
            ("holdout_removed", {"holdout": None}, True),
        ]
    )
    def test_same_rule_assignment(self, _name: str, later: dict[str, Any], expected: bool) -> None:
        at_launch = {"rule": _v2_document()["rules"][1]}
        now = {"rule": {**_v2_document()["rules"][1], **later}}

        assert same_rule_assignment(at_launch, now) is expected

    @parameterized.expand(
        [
            ("one_variant", {"variants": [{"key": "control", "weight": 100, "value": "off"}]}),
            (
                "variant_without_weight",
                {"variants": [{"key": "control", "value": "off"}, {"key": "test", "value": "on"}]},
            ),
            ("variant_with_boolean_weight", {"variants": [{"key": "a", "weight": True}, {"key": "b", "weight": 50}]}),
            ("variant_without_key", {"variants": [{"weight": 50}, {"key": "b", "weight": 50}]}),
            ("no_rollout_percentage", {"rollout_percentage": None}),
            ("holdout_without_percentage", {"holdout": {"seed": "holdout-seed"}}),
            ("no_paused_state", {"paused": None}),
            ("paused_state_not_a_boolean", {"paused": "false"}),
        ]
    )
    def test_snapshot_refuses_a_rule_it_cannot_read_in_full(self, _name: str, overrides: dict[str, Any]) -> None:
        with pytest.raises(ExperimentRuleError):
            _snapshot(_v2_document(**overrides))

    @parameterized.expand(
        [
            ("none", None),
            ("not_an_object", "snapshot"),
            ("no_rule", {"flag": {}}),
            ("no_flag", {"rule": {"id": EXPERIMENT_RULE_ID, "rule_type": "experiment"}}),
            (
                "rule_of_another_type",
                {"flag": {}, "rule": {"id": RELEASE_RULE_ID, "rule_type": "targeted_release", "value": "on"}},
            ),
            (
                "aggregation_that_is_no_index",
                {**_snapshot(), "flag": {**_snapshot()["flag"], "aggregation_group_type_index": "1"}},
            ),
            ("no_flag_key", {**_snapshot(), "flag": {**_snapshot()["flag"], "key": None}}),
        ]
    )
    def test_reader_refuses_a_snapshot_that_is_not_one(self, _name: str, snapshot: object) -> None:
        with pytest.raises(ExperimentRuleError):
            experiment_rule_from_snapshot(snapshot)

    @parameterized.expand(
        [
            ("v1_document", {"groups": [{"properties": [], "rollout_percentage": 40}]}, "v1"),
            ("unsupported_document", {"version": 3, "rules": []}, "unsupported"),
        ]
    )
    def test_only_a_config_version_2_document_has_rules(self, _name: str, filters: dict, expected_kind: str) -> None:
        for read in (experiment_rule_ids, lambda document: _snapshot(document)):
            with pytest.raises(ConfigFormatError) as exc_info:
                read(filters)
            assert exc_info.value.config_format.kind == expected_kind

    @parameterized.expand(
        [
            ("same_spelling", EXPERIMENT_RULE_ID, EXPERIMENT_RULE_ID, True),
            ("upper_case", EXPERIMENT_RULE_ID, EXPERIMENT_RULE_ID.upper(), True),
            ("uuid_object", EXPERIMENT_RULE_ID, UUID(EXPERIMENT_RULE_ID), True),
            ("other_rule", EXPERIMENT_RULE_ID, RELEASE_RULE_ID, False),
            ("not_a_uuid", "checkout", "checkout", False),
            ("none", None, EXPERIMENT_RULE_ID, False),
        ]
    )
    def test_same_rule_id(self, _name: str, stored: object, wanted: object, expected: bool) -> None:
        assert same_rule_id(stored, wanted) is expected


V1_GROUPS = [{"properties": [], "rollout_percentage": 40}]
UNSUPPORTED_DOCUMENTS = [
    ("v2_document", {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}),
    ("v2_discriminator_over_v1_keys", {"version": 2, "groups": V1_GROUPS}),
    ("string_discriminator", {"version": "1", "groups": V1_GROUPS}),
    ("boolean_discriminator", {"version": True, "groups": V1_GROUPS}),
    ("null_discriminator", {"version": None, "groups": V1_GROUPS}),
    ("unknown_future_version", {"version": 3, "groups": V1_GROUPS}),
]
ACCESSORS = (
    "conditions",
    "has_feature_enrollment",
    "holdout",
    "aggregation_group_type_index",
    "variants",
    "uses_cohorts",
)


class TestModelAccessorsRequireV1:
    @parameterized.expand(UNSUPPORTED_DOCUMENTS)
    def test_accessors_raise_instead_of_reading_an_empty_v1_flag(self, _name, filters):
        flag = FeatureFlag(filters=filters)
        for accessor in ACCESSORS:
            with pytest.raises(ConfigFormatError):
                getattr(flag, accessor)
        with pytest.raises(ConfigFormatError):
            flag.get_payload("true")
        assert flag.is_eligible_for_experiment is False
        assert flag.get_analytics_metadata() == {
            "feature_flag_id": flag.id,
            "created_at": flag.created_at,
            "config_format": "v2" if filters.get("version") == 2 else "unsupported",
        }

    @parameterized.expand(
        [
            ("empty", {}, [], [], None, None, False),
            ("explicit_version_1", {"version": 1, "groups": V1_GROUPS}, V1_GROUPS, [], None, None, False),
            ("null_groups", {"groups": None}, [], [], None, None, False),
            ("null_multivariate", {"multivariate": None}, [], [], None, None, False),
            ("null_variants", {"multivariate": {"variants": None}}, [], [], None, None, False),
            ("null_payloads_and_enrollment", {"payloads": None, "feature_enrollment": None}, [], [], None, None, False),
            (
                "full_shape",
                {
                    "groups": V1_GROUPS,
                    "multivariate": {"variants": [{"key": "a", "rollout_percentage": 100}]},
                    "payloads": {"a": "1"},
                    "holdout": {"id": 7},
                    "aggregation_group_type_index": 2,
                    "feature_enrollment": True,
                },
                V1_GROUPS,
                [{"key": "a", "rollout_percentage": 100}],
                {"id": 7},
                2,
                True,
            ),
        ]
    )
    def test_v1_shapes_keep_their_values(self, _name, filters, conditions, variants, holdout, index, enrolled):
        flag = FeatureFlag(filters=filters)
        assert flag.conditions == conditions
        assert flag.variants == variants
        assert flag.holdout == holdout
        assert flag.aggregation_group_type_index == index
        assert flag.has_feature_enrollment is enrolled
        assert flag.get_payload("a") == (filters.get("payloads") or {}).get("a")
        assert flag.get_analytics_metadata()["groups_count"] == len(conditions)


class TestAnalyticsMetadataRecordsRolloutAndIdentity:
    @parameterized.expand(
        [
            ("absent", [{"properties": []}], [None], False),
            ("explicit_null", [{"properties": [], "rollout_percentage": None}], [None], False),
            ("zero", [{"properties": [], "rollout_percentage": 0}], [0], False),
            ("fifty", [{"properties": [], "rollout_percentage": 50}], [50], True),
            ("hundred", [{"properties": [], "rollout_percentage": 100}], [100], True),
        ]
    )
    def test_each_condition_reports_its_stored_rollout(self, _name, groups, expected, expected_has_rollout):
        metadata = FeatureFlag(filters={"groups": groups}).get_analytics_metadata()
        assert metadata["condition_rollout_percentages"] == expected
        assert metadata["has_rollout_percentage"] is expected_has_rollout

    def test_absent_and_zero_stay_distinct(self):
        absent = FeatureFlag(filters={"groups": [{"properties": []}]}).get_analytics_metadata()
        zero = FeatureFlag(filters={"groups": [{"properties": [], "rollout_percentage": 0}]}).get_analytics_metadata()
        assert absent["condition_rollout_percentages"] == [None]
        assert zero["condition_rollout_percentages"] == [0]
        assert absent["has_rollout_percentage"] == zero["has_rollout_percentage"]

    def test_rollouts_keep_condition_order(self):
        groups = [
            {"properties": [], "rollout_percentage": 100},
            {"properties": [], "rollout_percentage": 0},
            {"properties": []},
        ]
        metadata = FeatureFlag(filters={"groups": groups}).get_analytics_metadata()
        assert metadata["condition_rollout_percentages"] == [100, 0, None]

    def test_metadata_carries_the_flag_id(self):
        flag = FeatureFlag(filters={"groups": V1_GROUPS})
        flag.id = 4321
        assert flag.get_analytics_metadata()["feature_flag_id"] == 4321

    def test_unreadable_config_still_reports_the_flag_id(self):
        flag = FeatureFlag(filters={"version": 2})
        flag.id = 99
        metadata = flag.get_analytics_metadata()
        assert metadata["feature_flag_id"] == 99
        assert metadata["config_format"] == "v2"


class TestGetCohortIdsReadsEitherFormat:
    @parameterized.expand([(name, filters) for name, filters in UNSUPPORTED_DOCUMENTS if name != "v2_document"])
    def test_rejects_documents_in_no_readable_format(self, _name, filters):
        with pytest.raises(ConfigFormatError):
            FeatureFlag(filters=filters).get_cohort_ids()

    def test_reads_a_v2_document(self):
        filters = {"version": 2, "return_type": "boolean", "default_value": False, "rules": []}
        assert FeatureFlag(filters=filters).get_cohort_ids() == []

    def test_a_non_integer_cohort_id_raises_in_v1_and_is_skipped_in_v2(self):
        prop = {"key": "id", "type": "cohort", "value": "abc"}
        with pytest.raises(ValueError):
            FeatureFlag(filters={"groups": [{"properties": [prop]}]}).get_cohort_ids()
        rule = {
            "id": "11111111-1111-4111-8111-111111111111",
            "rule_type": "targeted_release",
            "targeting": {"properties": [prop]},
            "value": True,
        }
        filters = {"version": 2, "return_type": "boolean", "default_value": False, "rules": [rule]}
        assert FeatureFlag(filters=filters).get_cohort_ids() == []


class TestScheduledChangeBuilderRequiresV1:
    @parameterized.expand(UNSUPPORTED_DOCUMENTS)
    def test_v1_merges_fail_closed_and_status_changes_do_not_read_the_document(self, _name, filters):
        flag = FeatureFlag(filters=filters)
        for payload in (
            {"operation": "add_release_condition", "value": {"groups": V1_GROUPS}},
            {"operation": "update_variants", "value": {"variants": []}},
        ):
            with pytest.raises(ConfigFormatError):
                build_scheduled_change_serializer_data(flag, payload)
        assert build_scheduled_change_serializer_data(flag, {"operation": "update_status", "value": True}) == {
            "active": True
        }


TRANSFORMS = [
    ("restrict_groups_to_cohort", lambda filters: restrict_groups_to_cohort(filters, 42, **MARKER_KWARGS)),
    ("strip_group_cohort_restriction", lambda filters: strip_group_cohort_restriction(filters, **MARKER_KWARGS)),
    ("groups_carry_restriction_marker", lambda filters: groups_carry_restriction_marker(filters, marker_key="m")),
    ("replace_variant_distribution", lambda filters: replace_variant_distribution(filters, [])),
    ("replace_release_conditions", lambda filters: replace_release_conditions(filters, [])),
    ("set_holdout", lambda filters: set_holdout(filters, holdout_id=None, exclusion_percentage=None)),
    ("set_feature_enrollment", lambda filters: set_feature_enrollment(filters, True)),
    ("group_cohort_restriction_blocker", group_cohort_restriction_blocker),
    ("set_release_condition_rollout", lambda filters: set_release_condition_rollout(filters, 0, 10)),
    ("_leads_with_unconditional_rollout", _leads_with_unconditional_rollout),
    ("roll_out_to_everyone", roll_out_to_everyone),
    ("without_payloads", without_payloads),
    ("stored_payloads", stored_payloads),
]


class TestFilterTransformsRequireV1:
    @parameterized.expand(
        [
            (f"{transform_name}_{document_name}", transform, filters)
            for transform_name, transform in TRANSFORMS
            for document_name, filters in UNSUPPORTED_DOCUMENTS
        ]
    )
    def test_transforms_raise_before_copying(self, _name, transform, filters):
        pristine = deepcopy(filters)
        with pytest.raises(ConfigFormatError):
            transform(filters)
        assert filters == pristine


class TestClearFeatureEnrollmentRequiresV1(APIBaseTest):
    @parameterized.expand(UNSUPPORTED_DOCUMENTS)
    def test_refuses_before_either_write(self, _name, filters):
        flag = FeatureFlag.objects.create(team=self.team, key="other-format", filters=filters, version=2)
        with pytest.raises(ConfigFormatError):
            clear_feature_enrollment(flag.id, team=self.team)
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (filters, 2)
