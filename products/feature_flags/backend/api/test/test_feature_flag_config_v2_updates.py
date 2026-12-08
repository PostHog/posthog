"""Config version 2 update path: full-document replacement, identity, concurrency and admission.

Both writer flags are off in tests, so the closed-path tests run as production does and the
admitted ones stub the flag client for one project. Create, enable, disable and soft delete are
covered in test_feature_flag_config_v2_lifecycle. These flags are invented test rows.
"""

import copy
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from posthog.test.base import APIBaseTest, NonAtomicBaseTest
from unittest.mock import patch

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.api.utils import ServiceRequest
from posthog.constants import AvailableFeature
from posthog.models import Organization, Team
from posthog.models.activity_logging.activity_log import ActivityLog

from products.approvals.backend.models import ApprovalPolicy, ChangeRequest
from products.approvals.backend.serializers import ApprovalPolicySerializer
from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer
from products.feature_flags.backend.api.test.feature_flag_write_test_helpers import (
    SALARY,
    SALARY_CONDITION,
    restrict_properties,
)
from products.feature_flags.backend.facade import (
    api as flag_facade,
    config_writes,
)
from products.feature_flags.backend.models import FeatureFlag

RULE_A = "3f3b7a9e-8f2e-4f4b-9c7d-2a1e5b6c8d90"
RULE_B = "b1c2d3e4-f5a6-4b7c-8d9e-0f1a2b3c4d5e"
SEED_B = "7c9e6f82-1a2b-4c3d-9e8f-5a6b7c8d9e0f"
RULE_C = "d3e4f5a6-b7c8-4d9e-a0f1-2b3c4d5e6f70"
SEED_C = "c0ffee00-1a2b-4c3d-9e8f-5a6b7c8d9e0f"
HOLDOUT_SEED_C = "f00dcafe-1a2b-4c3d-9e8f-5a6b7c8d9e0f"
UNKNOWN_RULE = "00000000-0000-4000-8000-000000000000"


type JsonValue = bool | int | float | str | None | list["JsonValue"] | dict[str, "JsonValue"]


def admit_v2(team_id: int, *, creation: bool = False):
    """Turn the writer flags on for one project the way the local flag client would answer."""
    enabled = {config_writes.V2_WRITES_FLAG} | ({config_writes.V2_CREATION_FLAG} if creation else set())

    def evaluate(key: str, distinct_id: str, **kwargs: Any) -> bool:
        return key in enabled and kwargs.get("groups", {}).get("project") == str(team_id)

    return patch("posthoganalytics.feature_enabled", side_effect=evaluate)


def targeted(rule_id: str | None = RULE_A, **extra: Any) -> dict:
    rule = {"rule_type": "targeted_release", "targeting": {"properties": []}, "value": True, **extra}
    return {"id": rule_id, **rule} if rule_id is not None else rule


def rollout(rule_id: str | None = RULE_B, seed: str | None = SEED_B, **extra: Any) -> dict:
    rule: dict[str, Any] = {
        "rule_type": "percentage_rollout",
        "targeting": {"properties": []},
        "value": True,
        "rollout_percentage": 25,
        "on_rollout_miss": "continue",
        "assignment_algorithm": "sha1_60_v1",
        **extra,
    }
    if rule_id is not None:
        rule = {"id": rule_id, **rule}
    if seed is not None:
        rule["seed"] = seed
    return rule


def experiment(rule_id: str | None = RULE_C, seed: str | None = SEED_C, **extra: Any) -> dict:
    rule: dict[str, Any] = {
        "rule_type": "experiment",
        "targeting": {"properties": []},
        "paused": False,
        "rollout_percentage": 100,
        "on_rollout_miss": "continue",
        "assignment_algorithm": "sha1_60_v1",
        "variants": [
            {"key": "control", "weight": 50, "value": False},
            {"key": "test", "weight": 50, "value": True},
        ],
        **extra,
    }
    if rule_id is not None:
        rule = {"id": rule_id, **rule}
    if seed is not None:
        rule["seed"] = seed
    return rule


def local_holdout(seed: str | None = HOLDOUT_SEED_C, exclusion_percentage: float = 10) -> dict:
    holdout: dict[str, Any] = {"exclusion_percentage": exclusion_percentage}
    if seed is not None:
        holdout["seed"] = seed
    return holdout


def config(*rules: dict, **extra: Any) -> dict:
    return {"version": 2, "return_type": "boolean", "default_value": False, "rules": list(rules), **extra}


class TestWriterAdmission(SimpleTestCase):
    def test_the_gate_evaluates_locally_for_the_project_and_captures_nothing(self) -> None:
        with patch("posthoganalytics.feature_enabled", return_value=True) as feature_enabled:
            assert config_writes.v2_write_limits(42) is not None
        kwargs = feature_enabled.call_args.kwargs
        assert kwargs["only_evaluate_locally"] is True
        assert kwargs["send_feature_flag_events"] is False
        assert kwargs["groups"] == {"project": "42"}
        assert kwargs["group_properties"] == {"project": {"id": "42"}}

    def test_a_broken_client_reads_closed_and_is_logged(self) -> None:
        with (
            patch("posthoganalytics.feature_enabled", side_effect=RuntimeError("boom")),
            patch.object(config_writes, "logger") as logger,
        ):
            assert config_writes.v2_write_limits(42) is None
            assert config_writes.v2_creation_enabled(42) is False
        assert logger.warning.call_args.args[0] == "feature_flag_rules_v2_flag_evaluation_failed"
        assert logger.warning.call_args.kwargs["team_id"] == 42


class V2UpdateTestCase(APIBaseTest):
    def flag(self, filters: dict | None = None, **extra: Any) -> FeatureFlag:
        flag = FeatureFlag.objects.create(
            team=self.team,
            key=extra.pop("key", "v2-flag"),
            filters=filters if filters is not None else config(targeted(), rollout()),
            version=3,
            created_by=self.user,
            **extra,
        )
        self._activity_qs(flag).delete()
        return flag

    def patch_flag(self, flag: FeatureFlag, data: dict, method: str = "patch"):
        return getattr(self.client, method)(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", data, format="json"
        )

    def post_action(self, flag: FeatureFlag, action: str, data: dict | None = None):
        url = f"/api/projects/{self.team.id}/feature_flags/{flag.id}/{action}/"
        return self.client.post(url, data or {}, format="json")

    def post_flag(self, data: dict):
        return self.client.post(f"/api/projects/{self.team.id}/feature_flags/", data, format="json")

    def _activity_qs(self, flag: FeatureFlag):
        return ActivityLog.objects.filter(team_id=self.team.id, scope="FeatureFlag", item_id=str(flag.id))

    def activity(self, flag: FeatureFlag) -> list[ActivityLog]:
        return list(self._activity_qs(flag).order_by("created_at"))

    @staticmethod
    def changed_fields(entry: ActivityLog) -> set[str]:
        return {change["field"] for change in (entry.detail or {})["changes"]}


class TestV2WritesAreClosed(V2UpdateTestCase):
    """With production settings no create, replacement or enable reaches the v2 path, through any entrypoint."""

    @parameterized.expand(["patch", "put"])
    def test_http_v2_replacement_is_rejected_and_writes_nothing(self, method: str) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.patch_flag(flag, {"key": flag.key, "version": 3, "filters": config(targeted())}, method=method)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # A supplied discriminator is refused before the stored format is read: unchanged
        # precedence, unchanged code.
        assert response.json()["code"] == "reserved_config_version"
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.version == 3

    def test_http_metadata_only_update_is_rejected(self) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "name": "Renamed"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unsupported_config_version"
        flag.refresh_from_db()
        assert flag.version == 3

    def test_http_v2_create_is_reserved(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/", {"key": "new-v2", "filters": config()}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "reserved_config_version"
        assert not FeatureFlag.objects.filter(key="new-v2").exists()

    def test_facade_update_is_rejected(self) -> None:
        flag = self.flag()
        with self.assertRaises(Exception) as caught:
            flag_facade.update_flag(flag, {"version": 3, "filters": config(targeted())}, team=self.team, user=self.user)
        assert "reserved_config_version" in str(caught.exception.detail)  # type: ignore[attr-defined]
        flag.refresh_from_db()
        assert flag.version == 3

    def test_system_write_is_rejected(self) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        with self.assertRaises(ValidationError) as caught:
            flag_facade.update_flag(flag, {"version": 3, "filters": config(targeted())}, team=self.team, user=None)
        assert caught.exception.get_codes() == {"filters": ["reserved_config_version"]}
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.version == 3

    def test_direct_serializer_is_rejected(self) -> None:
        flag = self.flag()
        serializer = FeatureFlagSerializer(flag, data={"filters": config(targeted())}, partial=True)
        assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == "reserved_config_version"

    def test_approval_replay_is_rejected(self) -> None:
        flag = self.flag()
        serializer = FeatureFlagSerializer(
            flag,
            data={"filters": config(targeted())},
            partial=True,
            context={"request": ServiceRequest(self.user, method="PATCH"), "approval_apply": True},
        )
        assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == "reserved_config_version"

    def test_facade_and_direct_serializer_creates_are_reserved(self) -> None:
        with self.assertRaises(ValidationError) as caught:
            flag_facade.create_flag({"key": "new-v2", "filters": config()}, team=self.team, user=self.user)
        assert caught.exception.get_codes() == {"filters": ["reserved_config_version"]}
        serializer = FeatureFlagSerializer(
            data={"key": "new-v2", "filters": config()},
            context={"request": ServiceRequest(self.user), "team_id": self.team.id, "project_id": self.team.project_id},
        )
        assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == "reserved_config_version"
        assert not FeatureFlag.objects.filter(key="new-v2").exists()

    def test_enabling_is_rejected_without_admission(self) -> None:
        flag = self.flag(active=False)
        response = self.patch_flag(flag, {"version": 3, "active": True})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unsupported_config_version"
        flag.refresh_from_db()
        assert not flag.active
        assert flag.version == 3


@override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES={"*"})
class AdmittedV2TestCase(V2UpdateTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(admit_v2(self.team.id))


class TestAdmittedV2Updates(AdmittedV2TestCase):
    def test_v1_update_keeps_v1_behavior_when_v2_is_admitted(self) -> None:
        flag = self.flag({"groups": [{"properties": [], "rollout_percentage": 25}]}, active=True)
        response = self.patch_flag(flag, {"active": False})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert not flag.active
        assert flag.filters == {"groups": [{"properties": [], "rollout_percentage": 25}]}
        assert flag.version == 4

    def test_rollback_reason_fields_do_not_block_a_v2_update(self) -> None:
        flag = self.flag(active=True)
        response = self.patch_flag(
            flag, {"version": 3, "active": False, "ask_rollback_reason": True, "rollback_reason": "errors"}
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert not flag.active

    def test_v2_create_stays_reserved_while_creation_is_closed(self) -> None:
        response = self.post_flag({"key": "new-v2", "filters": config()})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "reserved_config_version"
        assert not FeatureFlag.objects.filter(team=self.team, key="new-v2").exists()

    def test_full_document_replaces_and_saves_once(self) -> None:
        flag = self.flag()
        replacement = config(targeted(description="Kept", metadata={"owner": "growth"}))
        response = self.patch_flag(flag, {"version": 3, "filters": replacement})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters == replacement  # the removed rollout rule is gone, nothing merged back
        assert flag.version == 4

    def test_empty_rules_list_is_a_valid_document(self) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "filters": config()})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters == config()

    def test_optional_fields_omitted_by_the_replacement_are_removed(self) -> None:
        flag = self.flag(config(targeted(description="Old", metadata={"a": 1})))
        response = self.patch_flag(flag, {"version": 3, "filters": config(targeted())})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters["rules"][0] == targeted()

    @parameterized.expand(
        [
            ("empty", {}),
            ("fragment", {"version": 2, "rules": []}),
            ("v1_shape", {"version": 2, "return_type": "boolean", "default_value": False, "groups": []}),
            ("downgrade", {"version": 1, "groups": []}),
            ("no_discriminator", {"return_type": "boolean", "default_value": False, "rules": []}),
        ]
    )
    def test_incomplete_or_reshaped_documents_are_rejected(self, _name: str, filters: dict) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.patch_flag(flag, {"version": 3, "filters": filters})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.version == 3

    @parameterized.expand([("null", None), ("list", []), ("string", "x")])
    def test_non_object_filters_are_rejected(self, _name: str, filters: Any) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "filters": filters})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.version == 3

    def test_omitted_filters_preserves_the_config_exactly(self) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.patch_flag(flag, {"version": 3, "name": "Renamed"})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.name == "Renamed"
        assert flag.version == 4

    @parameterized.expand([("false_default", {"default_value": False}), ("true_default", {"default_value": True})])
    def test_document_level_values_round_trip(self, _name: str, extra: dict) -> None:
        flag = self.flag()
        document = config(targeted(), **extra)
        response = self.patch_flag(flag, {"version": 3, "filters": document})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters == document

    @parameterized.expand(
        [
            ("null_boolean_default", config(targeted(), default_value=None), "filters__default_value"),
            (
                "text_under_a_number_comparison",
                config(
                    targeted(
                        targeting={"properties": [{"key": "seats", "type": "person", "operator": "gt", "value": "ten"}]}
                    )
                ),
                "filters__rules__0__targeting__properties__0__value",
            ),
        ]
    )
    def test_documents_the_contract_rules_out_are_not_stored(self, _name: str, document: dict, attr: str) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.patch_flag(flag, {"version": 3, "filters": document})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == attr
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (stored, 3)

    @parameterized.expand(
        [
            ("string", "compact", "compact"),
            ("number", 2, 2.0),
            ("object", {"a": 1, "b": [True]}, {"b": [True], "a": 1}),
        ]
    )
    def test_typed_documents_replace_and_report_warnings(
        self, return_type: str, upper: JsonValue, lower: JsonValue
    ) -> None:
        flag = self.flag(
            config(targeted(value=upper), rollout(value=upper), return_type=return_type, default_value=None)
        )
        # The same JSON value, spelled differently, below a partial rollout that continues on a miss.
        document = config(rollout(value=upper), targeted(value=lower), return_type=return_type, default_value=None)
        with patch("products.feature_flags.backend.api.feature_flag.logger.info") as info:
            response = self.patch_flag(flag, {"version": 3, "filters": document})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters == document
        assert info.call_args.kwargs["extra"]["codes"] == ["ROLLOUT_MISS_CAN_ENTER_LOWER_RULE"]

    @parameterized.expand(
        [
            ("values_of_the_new_type", config(targeted(value="compact"), return_type="string", default_value=None)),
            ("only_the_type", config(targeted(), return_type="string")),
        ]
    )
    def test_return_type_cannot_change(self, _name: str, document: dict) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.patch_flag(flag, {"version": 3, "filters": document})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["attr"], response.json()["detail"]) == (
            "filters__return_type",
            "Cannot be changed after the flag is created.",
        )
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (stored, 3)

    @parameterized.expand([("zero", 0), ("hundred", 100), ("two_decimals", 33.33)])
    def test_percentages_round_trip(self, _name: str, percentage: Any) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "filters": config(rollout(rollout_percentage=percentage))})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters["rules"][0]["rollout_percentage"] == percentage


class TestV2PropertyAccessControl(AdmittedV2TestCase):
    def setUp(self) -> None:
        super().setUp()
        restrict_properties(self, [SALARY])

    @parameterized.expand(
        [
            (
                "adds_restricted_property",
                config(targeted()),
                config(targeted(targeting={"properties": [SALARY_CONDITION]})),
            ),
            (
                "changes_flag_holding_restricted_property",
                config(targeted(targeting={"properties": [SALARY_CONDITION]}), rollout()),
                config(targeted(targeting={"properties": [SALARY_CONDITION]})),
            ),
        ]
    )
    def test_targeting_change_using_a_property_the_member_cannot_read_is_rejected(
        self, _name: str, stored: dict, replacement: dict
    ) -> None:
        flag = self.flag(stored)
        response = self.patch_flag(flag, {"version": 3, "filters": replacement})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "restricted_property"
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (stored, 3)

    @parameterized.expand(
        [
            (
                "without_server_owned_seeds",
                config(targeted(targeting={"properties": [SALARY_CONDITION]}), rollout()),
                config(targeted(targeting={"properties": [SALARY_CONDITION]}), rollout(seed=None)),
            ),
            (
                "unchanged",
                config(targeted(targeting={"properties": [SALARY_CONDITION]})),
                config(targeted(targeting={"properties": [SALARY_CONDITION]})),
            ),
        ]
    )
    def test_echo_of_a_flag_holding_a_restricted_property_saves(self, _name: str, stored: dict, echo: dict) -> None:
        flag = self.flag(stored)
        response = self.patch_flag(flag, {"version": 3, "name": "Renamed", "filters": echo})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.name, flag.filters) == ("Renamed", stored)


class TestServerOwnedIdentity(AdmittedV2TestCase):
    def test_new_rules_get_server_identity(self) -> None:
        flag = self.flag(config())
        submitted = config(targeted(rule_id=None), rollout(rule_id=None, seed=None))
        sent = copy.deepcopy(submitted)
        response = self.patch_flag(flag, {"version": 3, "filters": submitted})
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert submitted == sent  # the request document is never mutated in place
        flag.refresh_from_db()
        ids = [rule["id"] for rule in flag.filters["rules"]]
        assert len(set(ids)) == 2
        assert flag.filters["rules"][1]["seed"] not in (None, "")

    def test_identity_survives_reorder_and_unrelated_edits(self) -> None:
        flag = self.flag()
        response = self.patch_flag(
            flag,
            {"version": 3, "filters": config(rollout(rollout_percentage=90), targeted(value=False))},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert [rule["id"] for rule in flag.filters["rules"]] == [RULE_B, RULE_A]
        assert flag.filters["rules"][0]["seed"] == SEED_B

    def test_an_omitted_seed_is_taken_from_the_locked_row(self) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "filters": config(rollout(seed=None))})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters["rules"][0]["seed"] == SEED_B

    def test_a_rule_that_becomes_randomized_gets_a_fresh_seed(self) -> None:
        flag = self.flag(config(targeted()))
        response = self.patch_flag(flag, {"version": 3, "filters": config(rollout(rule_id=RULE_A, seed=None))})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters["rules"][0]["id"] == RULE_A
        assert flag.filters["rules"][0]["seed"] not in (None, "", SEED_B)

    @parameterized.expand(
        [
            ("unknown_id", config(targeted(rule_id=UNKNOWN_RULE))),
            ("hijacked_id", config(targeted(), targeted(rule_id=RULE_A, value=False))),
            ("null_id", config(targeted(rule_id=None) | {"id": None})),
            ("chosen_seed", config(rollout(rule_id=None, seed="chosen-by-client"))),
            ("changed_seed", config(rollout(seed="chosen-by-client"))),
        ]
    )
    def test_client_chosen_identity_is_rejected(self, _name: str, filters: dict) -> None:
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.patch_flag(flag, {"version": 3, "filters": filters})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.version == 3


class TestV2Concurrency(AdmittedV2TestCase):
    @parameterized.expand([("missing", {}), ("null", {"version": None}), ("string", {"version": "3"})])
    def test_an_absent_or_malformed_token_is_rejected(self, _name: str, data: dict) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"filters": config(targeted()), **data})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.version == 3

    def test_a_stale_token_conflicts_even_without_conflicting_fields(self) -> None:
        flag = self.flag()
        response = self.patch_flag(
            flag,
            {
                "version": 2,
                "filters": config(targeted()),
                # v1 would accept this as a non-conflicting stale update; a v2 replacement
                # rewrites the whole document, so the stale token alone is the conflict.
                "original_flag": {"name": flag.name},
            },
        )
        assert response.status_code == status.HTTP_409_CONFLICT
        assert response.json()["detail"] == (
            "This feature flag has changed since version 2; it is now at version 3. "
            "Nothing was written. Read the flag again and decide the change against its current definition."
        )
        flag.refresh_from_db()
        assert flag.version == 3

    def test_a_stale_token_conflicts_before_a_v1_field_in_the_replacement_is_read(self) -> None:
        flag = self.flag(active=False)
        v1_groups = [{"properties": [{"key": "other-flag", "type": "flag", "value": "true"}]}]
        response = self.patch_flag(
            flag, {"version": 2, "active": True, "filters": {**config(targeted()), "groups": v1_groups}}
        )
        assert response.status_code == status.HTTP_409_CONFLICT, response.json()

    def test_the_token_applies_to_metadata_only_updates(self) -> None:
        flag = self.flag()
        assert self.patch_flag(flag, {"name": "No token"}).status_code == status.HTTP_400_BAD_REQUEST
        assert self.patch_flag(flag, {"version": 1, "name": "Stale"}).status_code == status.HTTP_409_CONFLICT
        flag.refresh_from_db()
        assert flag.version == 3

    def test_a_second_writer_on_a_stale_instance_cannot_reuse_a_version(self) -> None:
        flag = self.flag()
        stale = FeatureFlag.objects.get(pk=flag.pk)
        assert self.patch_flag(flag, {"version": 3, "filters": config(targeted())}).status_code == 200
        response = self.patch_flag(stale, {"version": 3, "filters": config(rollout())})
        assert response.status_code == status.HTTP_409_CONFLICT
        flag.refresh_from_db()
        assert flag.version == 4
        assert flag.filters == config(targeted())

    @parameterized.expand([("team", True), ("organization", False)])
    def test_a_policy_enabled_after_validation_denies_the_update(self, _name: str, team_policy: bool) -> None:
        flag = self.flag()
        serializer = FeatureFlagSerializer(
            flag,
            data={"version": 3, "name": "Renamed"},
            partial=True,
            context={
                "request": ServiceRequest(self.user, method="PATCH"),
                "team_id": self.team.id,
                "project_id": self.team.project_id,
            },
        )
        serializer.is_valid(raise_exception=True)
        policy = ApprovalPolicySerializer(
            data={"action_key": "feature_flag.update", "approver_config": {"quorum": 1}, "enabled": True}
        )
        policy.is_valid(raise_exception=True)
        policy.save(organization=self.organization, team=self.team if team_policy else None)

        with self.assertRaises(ValidationError) as error:
            serializer.save()

        assert error.exception.get_codes() == ["unsupported_config_version"]
        flag.refresh_from_db()
        assert flag.name != "Renamed"
        assert flag.version == 3


class TestV2ApprovalPolicyLocking(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def test_different_flags_in_an_organization_can_update_concurrently(self) -> None:
        first = FeatureFlag.objects.create(team=self.team, key="v2-first", filters=config(), version=3)
        second = FeatureFlag.objects.create(team=self.team, key="v2-second", filters=config(), version=3)

        def update_second_flag() -> None:
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '100ms'")
                    flag_facade.update_flag(second, {"version": 3, "name": "Second"}, team=self.team, user=self.user)
            finally:
                connection.close()

        with admit_v2(self.team.id), transaction.atomic():
            flag_facade.update_flag(first, {"version": 3, "name": "First"}, team=self.team, user=self.user)
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(update_second_flag).result(timeout=10)

        first.refresh_from_db()
        second.refresh_from_db()
        assert (first.name, first.version) == ("First", 4)
        assert (second.name, second.version) == ("Second", 4)

    @parameterized.expand(
        [
            ("team_create", True, False),
            ("org_create", False, False),
            ("team_enable", True, True),
            ("org_enable", False, True),
        ]
    )
    def test_policy_write_waits_for_flag_commit(self, _name: str, team_policy: bool, existing_policy: bool) -> None:
        team = self.team if team_policy else None
        policy = (
            ApprovalPolicy.objects.create(
                organization=self.organization,
                team=team,
                action_key="feature_flag.update",
                approver_config={"quorum": 1},
                enabled=False,
            )
            if existing_policy
            else None
        )
        flag = FeatureFlag.objects.create(team=self.team, key="v2-policy-lock", filters=config(), version=3)

        def enable_policy() -> None:
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '100ms'")
                    serializer = ApprovalPolicySerializer(
                        policy,
                        data={"action_key": "feature_flag.update", "approver_config": {"quorum": 1}, "enabled": True},
                        partial=existing_policy,
                    )
                    serializer.is_valid(raise_exception=True)
                    serializer.save(organization=self.organization, team=team)
            finally:
                connection.close()

        save_flag = FeatureFlag.save

        def save_with_concurrent_policy(instance: FeatureFlag, *args: Any, **kwargs: Any) -> None:
            save_flag(instance, *args, **kwargs)
            with ThreadPoolExecutor(max_workers=1) as executor:
                with self.assertRaises(OperationalError) as error:
                    executor.submit(enable_policy).result(timeout=10)
            assert getattr(error.exception.__cause__, "sqlstate", None) == "55P03"

        with (
            admit_v2(self.team.id),
            patch.object(FeatureFlag, "save", autospec=True, side_effect=save_with_concurrent_policy),
        ):
            flag_facade.update_flag(flag, {"version": 3, "name": "Renamed"}, team=self.team, user=self.user)

        flag.refresh_from_db()
        assert (flag.name, flag.version) == ("Renamed", 4)
        assert not ApprovalPolicy.objects.filter(organization=self.organization, enabled=True).exists()
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(enable_policy).result(timeout=10)
        assert ApprovalPolicy.objects.filter(organization=self.organization, team=team, enabled=True).exists()


class TestV2AdmissionBoundary(AdmittedV2TestCase):
    @parameterized.expand(
        [
            ("malformed", {"version": 2, "rules": "broken"}),
            ("malformed_experiment", config({"id": RULE_A, "rule_type": "experiment", "targeting": {}})),
            ("string_with_boolean_default", config(return_type="string")),
        ]
    )
    def test_unsupported_stored_configs_are_not_replaced(self, _name: str, stored: dict) -> None:
        flag = self.flag(stored)
        response = self.patch_flag(flag, {"version": 3, "filters": config(targeted(rule_id=None))})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.version == 3

    @parameterized.expand(
        [
            ("archived", {"archived": True, "active": False}),
            ("remote_config", {"is_remote_configuration": True}),
            ("encrypted", {"has_encrypted_payloads": True}),
            ("continuity", {"ensure_experience_continuity": True}),
            ("runtime", {"evaluation_runtime": "server"}),
            ("unknown", {"naem": "Renamed"}),
            ("read_only", {"created_at": "2026-01-01T00:00:00Z"}),
        ]
    )
    def test_unsupported_metadata_operations_are_rejected(self, _name: str, data: dict) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, **data})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unsupported_config_version"
        flag.refresh_from_db()
        assert flag.version == 3

    def test_supported_metadata_operations_work(self) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "name": "Renamed", "key": "v2-renamed", "tags": []})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.name, flag.key, flag.version) == ("Renamed", "v2-renamed", 4)

    def test_a_key_change_never_reads_v1_enrollment(self) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "key": "v2-renamed"})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.key, flag.filters) == ("v2-renamed", config(targeted(), rollout()))

    @parameterized.expand(["has_encrypted_payloads", "is_remote_configuration"])
    def test_unsupported_flag_families_are_not_admitted(self, field: str) -> None:
        # Not in the admitted family, so the write falls back to the closed path rather
        # than gaining a v2 route through it.
        flag = self.flag(
            has_encrypted_payloads=field == "has_encrypted_payloads",
            is_remote_configuration=field == "is_remote_configuration",
        )
        response = self.patch_flag(flag, {"version": 3, "filters": config(targeted())})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "reserved_config_version"
        flag.refresh_from_db()
        assert flag.version == 3

    @parameterized.expand(
        [
            ("flag_policy", "feature_flag.update", False, True),
            # An organization that scopes policies by flag owner governs an experiment's flags
            # through its experiment policy. A config version 2 write has nowhere to send an
            # approval, so that policy has to deny it too, or the one family this organization
            # relies on would be the one a v2 write could walk past.
            ("experiment_policy", "experiment.update", True, True),
            # Before rollout an experiment policy is an unenforced copy of a flag policy, and it
            # outlives a deleted flag policy until the next sync.
            ("experiment_copy_before_rollout", "experiment.update", False, False),
        ]
    )
    def test_an_enabled_approval_policy_denies_the_update(
        self, _name: str, action_key: str, rolled_out: bool, denied: bool
    ) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key=action_key,
            approver_config={"quorum": 1, "users": [self.user.id]},
            enabled=True,
        )
        flag = self.flag()
        with patch("products.approvals.backend.ownership.scope_by_owner_state", return_value=rolled_out):
            response = self.patch_flag(flag, {"version": 3, "filters": config(targeted())})
        if not denied:
            assert response.status_code == status.HTTP_200_OK, response.json()
            return
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "unsupported_config_version"
        flag.refresh_from_db()
        assert flag.version == 3
        assert not ChangeRequest.objects.filter(organization=self.organization).exists()

    def test_a_context_less_caller_cannot_skip_the_approval_check(self) -> None:
        # A serializer built without a get_team context must still see the policy: the
        # approval gate derives the team from the instance for exactly these callers, so
        # returning early here would bypass an enabled policy rather than deny it.
        ApprovalPolicy.objects.create(
            organization=self.organization,
            team=self.team,
            action_key="feature_flag.update",
            approver_config={},
            enabled=True,
        )
        flag = self.flag()
        serializer = FeatureFlagSerializer(flag, data={"version": 3, "name": "Renamed"}, partial=True)
        assert not serializer.is_valid()
        assert "unsupported_config_version" in str(serializer.errors)
        flag.refresh_from_db()
        assert flag.version == 3

    def test_approval_replay_is_rejected_even_when_admitted(self) -> None:
        flag = self.flag()
        serializer = FeatureFlagSerializer(
            flag,
            data={"version": 3, "filters": config(targeted())},
            partial=True,
            context={"request": ServiceRequest(self.user, method="PATCH"), "approval_apply": True},
        )
        assert not serializer.is_valid()
        assert "unsupported_config_version" in str(serializer.errors)

    def test_the_facade_reaches_the_admitted_path(self) -> None:
        flag = self.flag()
        updated = flag_facade.update_flag(
            flag, {"version": 3, "filters": config(targeted())}, team=self.team, user=self.user
        )
        assert updated.filters == config(targeted())
        assert updated.version == 4

    def test_another_team_cannot_reach_the_flag(self) -> None:
        other = FeatureFlag.objects.create(
            team=Team.objects.create(organization=Organization.objects.create(name="other org")),
            key="other-v2",
            filters=config(targeted()),
            version=1,
        )
        response = self.patch_flag(other, {"version": 1, "filters": config()})
        assert response.status_code == status.HTTP_404_NOT_FOUND


def string_config(value: str, default: str | None, rule_id: str | None = RULE_A) -> dict:
    return config(targeted(rule_id=rule_id, value=value), return_type="string", default_value=default)


RULE_VALUE_DETAIL = 'Must be a non-empty string other than "false", "null", "true", $false or $true.'
DEFAULT_VALUE_DETAIL = 'Must be null or a non-empty string other than "false", "null", "true", $false or $true.'
RESERVED_STRING_VALUES = [
    ("rule_value", "$false", None, "filters__rules__0__value", RULE_VALUE_DETAIL),
    ("default_value", "compact", "$true", "filters__default_value", DEFAULT_VALUE_DETAIL),
    ("null_rule_value", "null", None, "filters__rules__0__value", RULE_VALUE_DETAIL),
    ("null_default_value", "compact", "null", "filters__default_value", DEFAULT_VALUE_DETAIL),
    ("true_rule_value", "true", None, "filters__rules__0__value", RULE_VALUE_DETAIL),
    ("false_default_value", "compact", "false", "filters__default_value", DEFAULT_VALUE_DETAIL),
]


class TestWriterOnlyRules(AdmittedV2TestCase):
    """The writer reserves `"false"`, `"null"`, `"true"`, `$false` and `$true` as string values. The caches accept them, so a stored one stays replaceable."""

    @parameterized.expand(RESERVED_STRING_VALUES)
    def test_create_rejects_a_reserved_value(
        self, _name: str, value: str, default: str | None, attr: str, detail: str
    ) -> None:
        with admit_v2(self.team.id, creation=True):
            response = self.post_flag({"key": "new-v2", "filters": string_config(value, default, rule_id=None)})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert (body["code"], body["attr"], body["detail"]) == ("invalid_input", attr, detail)
        assert not FeatureFlag.objects.filter(team=self.team, key="new-v2").exists()

    @parameterized.expand(RESERVED_STRING_VALUES)
    def test_update_rejects_a_reserved_value(
        self, _name: str, value: str, default: str | None, attr: str, detail: str
    ) -> None:
        flag = self.flag(string_config("compact", None))
        response = self.patch_flag(flag, {"version": 3, "filters": string_config(value, default)})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert (body["code"], body["attr"], body["detail"]) == ("invalid_input", attr, detail)
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (string_config("compact", None), 3)

    def test_a_stored_reserved_value_is_not_enabled_but_can_be_replaced(self) -> None:
        stored = string_config("$false", "$false")
        flag = self.flag(stored, active=False)
        response = self.patch_flag(flag, {"version": 3, "active": True})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["attr"], response.json()["detail"]) == (
            "filters",
            "This flag's stored configuration cannot be enabled through this API.",
        )
        flag.refresh_from_db()
        assert (flag.active, flag.filters, flag.version) == (False, stored, 3)

        response = self.patch_flag(flag, {"version": 3, "filters": string_config("compact", None)})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (string_config("compact", None), 4)

    def test_an_update_keeps_a_null_value_the_row_already_holds(self) -> None:
        flag = self.flag(string_config("null", "null"))
        replacement = config(targeted(value="null", description="Reviewed"), return_type="string", default_value="null")
        response = self.patch_flag(flag, {"version": 3, "filters": replacement})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (replacement, 4)

    def test_a_stored_null_value_can_be_enabled(self) -> None:
        flag = self.flag(string_config("null", "null"), active=False)
        response = self.patch_flag(flag, {"version": 3, "active": True})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.active, flag.version) == (True, 4)

    def test_a_stored_reserved_value_can_be_disabled(self) -> None:
        flag = self.flag(string_config("$false", None), active=True)
        response = self.patch_flag(flag, {"version": 3, "active": False})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.active, flag.version) == (False, 4)


def regex_config(*patterns: tuple[str, str], rule_id: str | None = RULE_A, **extra: Any) -> dict:
    properties = [{"key": "email", "type": "person", "operator": op, "value": value} for op, value in patterns]
    return config(targeted(rule_id=rule_id, targeting={"properties": properties}, **extra))


COMPILABLE = ("regex", r"@example\.com$")
UNCOMPILABLE_PATTERNS = [
    ("regex", "regex", "["),
    ("not_regex", "not_regex", "(?P<"),
    ("repetition_overflow", "regex", "a{4294967296}"),
    ("repetition_past_the_int_digit_limit", "regex", "a{" + "9" * 5000 + "}"),
    ("nesting_past_the_recursion_limit", "not_regex", "(" * 5000 + ")" * 5000),
]


class TestWriterRegexPatterns(AdmittedV2TestCase):
    """New patterns must compile with Python's `re`, as in v1; readers accept any, and a pattern the row holds is kept."""

    @parameterized.expand(UNCOMPILABLE_PATTERNS)
    def test_create_rejects_an_uncompilable_pattern(self, _name: str, operator: str, pattern: str) -> None:
        with admit_v2(self.team.id, creation=True):
            filters = regex_config(COMPILABLE, (operator, pattern), rule_id=None)
            response = self.post_flag({"key": "new-v2", "filters": filters})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["code"], response.json()["attr"], response.json()["detail"]) == (
            "invalid_input",
            "filters__rules__0__targeting__properties__1__value",
            "Must be a valid regular expression.",
        )
        assert not FeatureFlag.objects.filter(team=self.team, key="new-v2").exists()

    @parameterized.expand(UNCOMPILABLE_PATTERNS)
    def test_update_rejects_a_new_uncompilable_pattern(self, _name: str, operator: str, pattern: str) -> None:
        flag = self.flag(regex_config(COMPILABLE))
        response = self.patch_flag(flag, {"version": 3, "filters": regex_config(COMPILABLE, (operator, pattern))})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["attr"], response.json()["detail"]) == (
            "filters__rules__0__targeting__properties__1__value",
            "Must be a valid regular expression.",
        )
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (regex_config(COMPILABLE), 3)

    def test_an_update_keeps_patterns_the_row_already_holds(self) -> None:
        # The flags service compiles `\p{Lu}`, Python's `re` does not; `[` compiles in neither.
        held = [("regex", "["), ("not_regex", r"^\p{Lu}")]
        flag = self.flag(regex_config(*held))
        response = self.patch_flag(flag, {"version": 3, "filters": regex_config(*held, ("regex", "("))})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["attr"], response.json()["detail"]) == (
            "filters__rules__0__targeting__properties__2__value",
            "Must be a valid regular expression.",
        )

        replacement = regex_config(*held, description="Reviewed")
        response = self.patch_flag(flag, {"version": 3, "filters": replacement})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.filters, flag.version) == (replacement, 4)

    def test_a_stored_uncompilable_pattern_can_be_enabled(self) -> None:
        stored = regex_config(("regex", "["))
        flag = self.flag(stored, active=False)
        response = self.patch_flag(flag, {"version": 3, "active": True})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert (flag.active, flag.filters, flag.version) == (True, stored, 4)


class TestV2RequestBytes(AdmittedV2TestCase):
    def post_bytes(self, flag: FeatureFlag, body: str):
        return self.client.patch(
            f"/api/projects/{self.team.id}/feature_flags/{flag.id}/", body, content_type="application/json"
        )

    @parameterized.expand(
        [
            (
                "filters",
                '{"version": 3, "filters": {"version": 1, "version": 2, "return_type": "boolean", "default_value": false, "rules": []}}',
                "version",
            ),
            ("metadata", '{"version": 3, "name": "First", "name": "Second"}', "name"),
        ]
    )
    @override_settings(MIDDLEWARE=[])
    def test_duplicate_keys_in_the_request_bytes_are_rejected(self, _name: str, body: str, key: str) -> None:
        self.client.force_authenticate(user=self.user)
        flag = self.flag()
        stored = copy.deepcopy(flag.filters)
        response = self.post_bytes(flag, body)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (response.json()["code"], response.json()["attr"]) == ("invalid_input", None)
        assert f'"{key}"' in response.json()["detail"]
        flag.refresh_from_db()
        assert flag.filters == stored
        assert flag.version == 3

    @parameterized.expand([("nan", "NaN"), ("infinity", "Infinity"), ("precision", "33.333")])
    def test_lossy_numbers_never_become_valid(self, _name: str, literal: str) -> None:
        flag = self.flag()
        body = (
            '{"version": 3, "filters": {"version": 2, "return_type": "boolean", "default_value": false, '
            '"rules": [{"rule_type": "percentage_rollout", "targeting": {"properties": []}, "value": true, '
            f'"rollout_percentage": {literal}, "on_rollout_miss": "continue", '
            '"assignment_algorithm": "sha1_60_v1"}]}}'
        )
        response = self.post_bytes(flag, body)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.version == 3

    @parameterized.expand(
        [
            ("config", config(targeted(description="x" * 400)), 200),
            ("metadata", config(targeted(metadata={"note": "x" * 4000})), settings.MAX_FEATURE_FLAG_FILTER_SIZE_BYTES),
        ]
    )
    def test_an_oversized_stored_document_can_be_replaced_within_the_limits(
        self, _name: str, stored: dict, max_config_bytes: int
    ) -> None:
        flag = self.flag(stored)
        replacement = config(targeted())
        with override_settings(MAX_FEATURE_FLAG_FILTER_SIZE_BYTES=max_config_bytes):
            response = self.patch_flag(flag, {"version": 3, "filters": replacement})
        assert response.status_code == status.HTTP_200_OK, response.json()
        flag.refresh_from_db()
        assert flag.filters == replacement
        assert flag.version == 4

    def test_the_deployment_byte_limit_applies(self) -> None:
        flag = self.flag()
        with override_settings(MAX_FEATURE_FLAG_FILTER_SIZE_BYTES=200):
            response = self.patch_flag(flag, {"version": 3, "filters": config(targeted(description="x" * 400))})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "limit_exceeded"
        assert "configuration is too large" in response.json()["detail"]
        flag.refresh_from_db()
        assert flag.version == 3

    def test_the_metadata_byte_limit_applies(self) -> None:
        flag = self.flag()
        response = self.patch_flag(flag, {"version": 3, "filters": config(targeted(metadata={"note": "x" * 4000}))})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.version == 3

    def test_v1_only_keys_are_not_stripped_into_validity(self) -> None:
        # The v1 write path opportunistically drops these keys on save; doing that to a v2
        # document would turn a request the validator rejects into an accepted one.
        flag = self.flag()
        response = self.patch_flag(
            flag, {"version": 3, "filters": config(targeted(), super_groups=[], holdout_groups=[])}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        flag.refresh_from_db()
        assert flag.version == 3


class TestV2ValidationErrors(AdmittedV2TestCase):
    @parameterized.expand(
        [
            # Create fails in validate() and update in update(); DRF wraps the two differently.
            ("create", "invalid_input", "filters__rules__0__value", "Must be true or false."),
            ("update", "invalid_input", "filters__rules__0__value", "Must be true or false."),
            (
                "enable",
                "unsupported",
                "filters",
                "This flag's stored configuration cannot be enabled through this API.",
            ),
        ]
    )
    def test_the_response_names_the_first_invalid_field_in_attr(
        self, operation: str, code: str, attr: str, detail: str
    ) -> None:
        if operation == "create":
            filters = config(rollout(rule_id=None, seed=None, value="yes", rollout_percentage=150))
            with admit_v2(self.team.id, creation=True):
                response = self.post_flag({"key": "new-v2", "filters": filters})
        elif operation == "update":
            filters = config(rollout(value="yes", rollout_percentage=150))
            response = self.patch_flag(self.flag(), {"version": 3, "filters": filters})
        else:
            response = self.patch_flag(
                self.flag({"version": 2, "rules": "broken"}, active=False), {"version": 3, "active": True}
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"type": "validation_error", "code": code, "detail": detail, "attr": attr}

    def test_an_unknown_field_keeps_its_name_out_of_attr(self) -> None:
        response = self.patch_flag(self.flag(), {"version": 3, "filters": config(rollout(), rules__0__value=True)})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "unknown_field",
            "detail": "filters.rules__0__value: Unknown field.",
            "attr": "filters",
        }
