from types import SimpleNamespace
from typing import Any

from posthog.test.base import BaseTest

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail

from posthog.hogql.constants import FEATURE_FLAG_VARIANT_SENTINELS

from products.feature_flags.backend.api.feature_flag import FeatureFlagSerializer, _reject_serde_unsafe_filters
from products.feature_flags.backend.api.filters_schema import FEATURE_FLAG_PROPERTY_TYPES, FeatureFlagFiltersSerializer
from products.feature_flags.backend.encrypted_flag_payloads import REDACTED_PAYLOAD_VALUE
from products.feature_flags.backend.filters_validation import (
    CROSS_FIELD_CHECKS,
    PERSON_AGGREGATED_PROPERTY_TYPES,
    Violation,
    check_groups_non_empty_for_create,
    check_variant_rollout_sum,
    collect_cross_field_violations,
    collect_filters_violations,
    flatten_structural_errors,
)
from products.feature_flags.backend.models import FeatureFlag


def _multivariate(*variants: tuple[str, float]) -> dict[str, Any]:
    return {"variants": [{"key": key, "rollout_percentage": rollout} for key, rollout in variants]}


def _person_prop(**overrides: Any) -> dict[str, Any]:
    return {"key": "email", "type": "person", "operator": "icontains", "value": "@posthog.com", **overrides}


class TestFiltersValidation(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "variant_sum_under_100",
                {"multivariate": _multivariate(("a", 50), ("b", 49.9))},
                ["cross_field.variant_rollout_sum_not_100"],
            ),
            ("variant_sum_exactly_100", {"multivariate": _multivariate(("a", 50), ("b", 50))}, []),
            # Sums to 100.00000000000001; the flag UI accepts the same split.
            (
                "variant_sum_100_with_float_drift",
                {"multivariate": _multivariate(("a", 0.01), ("b", 64.04), ("c", 35.95))},
                [],
            ),
            # The smallest miss the flag UI can express, so the tolerance cannot swallow it.
            (
                "variant_sum_short_by_smallest_step",
                {"multivariate": _multivariate(("a", 50), ("b", 49.99))},
                ["cross_field.variant_rollout_sum_not_100"],
            ),
            (
                "variant_keys_duplicated",
                {"multivariate": _multivariate(("a", 50), ("a", 50))},
                ["cross_field.variant_keys_not_unique"],
            ),
            (
                "payload_key_not_a_variant",
                {"multivariate": _multivariate(("a", 100)), "payloads": {"b": "1"}},
                ["cross_field.payload_key_not_a_variant"],
            ),
            (
                "boolean_payload_key_not_true",
                {"payloads": {"false": "1"}},
                ["cross_field.payload_key_not_true"],
            ),
            ("boolean_payload_key_true", {"payloads": {"true": "1"}}, []),
            (
                "group_variant_not_a_variant",
                {"multivariate": _multivariate(("a", 100)), "groups": [{"variant": "b"}]},
                ["cross_field.group_variant_not_a_variant"],
            ),
            ("group_variant_empty_string_ignored", {"groups": [{"variant": ""}]}, []),
            (
                "person_aggregation_with_group_property",
                {"groups": [{"properties": [{"key": "k", "type": "group", "group_type_index": 0}]}]},
                ["cross_field.person_aggregation_property_type"],
            ),
            (
                "flag_level_aggregation_fallback_applies",
                {"aggregation_group_type_index": 0, "groups": [{"properties": [_person_prop()]}]},
                ["cross_field.group_aggregation_property_type"],
            ),
            (
                "explicit_null_aggregation_overrides_flag_level",
                {
                    "aggregation_group_type_index": 0,
                    "groups": [{"aggregation_group_type_index": None, "properties": [_person_prop()]}],
                },
                [],
            ),
            (
                "group_property_type_index_mismatch",
                {
                    "groups": [
                        {
                            "aggregation_group_type_index": 1,
                            "properties": [{"key": "k", "type": "group", "group_type_index": 0, "value": "x"}],
                        }
                    ]
                },
                ["cross_field.group_property_type_index_mismatch"],
            ),
            (
                "group_property_type_index_match",
                {
                    "groups": [
                        {
                            "aggregation_group_type_index": 1,
                            "properties": [
                                {"key": "k", "type": "group", "group_type_index": 1, "operator": "exact", "value": "x"}
                            ],
                        }
                    ]
                },
                [],
            ),
            (
                "account_property_in_group_aggregation",
                {
                    "groups": [
                        {
                            "aggregation_group_type_index": 0,
                            "properties": [
                                {
                                    "key": "01a2567d-4c8a-7b8f-a1d1-e26a204627c0",
                                    "type": "account_custom_property",
                                    "operator": "exact",
                                    "value": "x",
                                }
                            ],
                        }
                    ]
                },
                [],
            ),
            (
                "account_property_in_person_aggregation",
                {
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": "01a2567d-4c8a-7b8f-a1d1-e26a204627c0",
                                    "type": "account_custom_property",
                                    "operator": "exact",
                                    "value": "x",
                                }
                            ]
                        }
                    ]
                },
                ["cross_field.person_aggregation_property_type"],
            ),
            (
                "flag_property_wrong_operator",
                {"groups": [{"properties": [{"key": "1", "type": "flag", "operator": "exact", "value": True}]}]},
                ["cross_field.flag_property_requires_flag_evaluates_to"],
            ),
            (
                "flag_property_correct_operator",
                {
                    "groups": [
                        {"properties": [{"key": "1", "type": "flag", "operator": "flag_evaluates_to", "value": True}]}
                    ]
                },
                [],
            ),
            (
                "in_operator_on_person_property",
                {"groups": [{"properties": [_person_prop(operator="in", value=[1])]}]},
                ["cross_field.in_not_in_requires_cohort"],
            ),
            (
                "in_operator_on_cohort_property",
                {"groups": [{"properties": [{"key": "id", "type": "cohort", "operator": "in", "value": 5}]}]},
                [],
            ),
            (
                "not_in_operator_on_cohort_property",
                {"groups": [{"properties": [{"key": "id", "type": "cohort", "operator": "not_in", "value": 5}]}]},
                [],
            ),
            (
                "exact_operator_on_cohort_property",
                {"groups": [{"properties": [{"key": "id", "type": "cohort", "operator": "exact", "value": 5}]}]},
                ["cross_field.cohort_requires_in_or_not_in"],
            ),
            (
                "cohort_property_without_operator",
                {"groups": [{"properties": [{"key": "id", "type": "cohort", "value": 5}]}]},
                [],
            ),
            (
                "date_operator_unparseable_value",
                {"groups": [{"properties": [_person_prop(operator="is_date_after", value="not a date")]}]},
                ["cross_field.date_value_not_parseable"],
            ),
            (
                "date_operator_relative_value",
                {"groups": [{"properties": [_person_prop(operator="is_date_after", value="-30d")]}]},
                [],
            ),
            (
                "date_operator_iso_value",
                {"groups": [{"properties": [_person_prop(operator="is_date_exact", value="2024-01-01")]}]},
                [],
            ),
            (
                "regex_operator_numeric_value",
                {"groups": [{"properties": [_person_prop(operator="regex", value=5)]}]},
                ["cross_field.operator_requires_string_value"],
            ),
            (
                "gt_operator_numeric_value",
                {"groups": [{"properties": [_person_prop(operator="gt", value=5)]}]},
                [],
            ),
            (
                "gte_operator_float_value",
                {"groups": [{"properties": [_person_prop(operator="gte", value=1.5)]}]},
                [],
            ),
            (
                "lt_operator_string_value",
                {"groups": [{"properties": [_person_prop(operator="lt", value="5")]}]},
                [],
            ),
            (
                "lte_operator_boolean_value",
                {"groups": [{"properties": [_person_prop(operator="lte", value=True)]}]},
                ["cross_field.operator_requires_string_value"],
            ),
            (
                "gte_operator_value_over_f64_range",
                {"groups": [{"properties": [_person_prop(operator="gte", value=10**400)]}]},
                ["cross_field.operator_requires_string_value"],
            ),
            (
                "gt_operator_list_value",
                {"groups": [{"properties": [_person_prop(operator="gt", value=[5])]}]},
                ["cross_field.operator_requires_string_value"],
            ),
            (
                "icontains_operator_numeric_value",
                {"groups": [{"properties": [_person_prop(operator="icontains", value=5)]}]},
                ["cross_field.operator_requires_string_value"],
            ),
            (
                "multi_contains_string_value",
                {"groups": [{"properties": [_person_prop(operator="icontains_multi", value="a")]}]},
                ["cross_field.operator_requires_list_value"],
            ),
            (
                "multi_contains_list_value",
                {"groups": [{"properties": [_person_prop(operator="icontains_multi", value=["a"])]}]},
                [],
            ),
            (
                "semver_invalid_value",
                {"groups": [{"properties": [_person_prop(operator="semver_gt", value="abc")]}]},
                ["cross_field.semver_value_invalid"],
            ),
            (
                "semver_valid_value",
                {"groups": [{"properties": [_person_prop(operator="semver_gt", value="1.2.3")]}]},
                [],
            ),
            (
                "semver_wildcard_value",
                {"groups": [{"properties": [_person_prop(operator="semver_wildcard", value="1.2.*")]}]},
                [],
            ),
            (
                "semver_non_string_value",
                {"groups": [{"properties": [_person_prop(operator="semver_eq", value=123)]}]},
                ["cross_field.semver_value_invalid"],
            ),
            (
                "starts_with_string_value",
                {"groups": [{"properties": [_person_prop(operator="starts_with", value="posthog")]}]},
                [],
            ),
            (
                "starts_with_numeric_value",
                {"groups": [{"properties": [_person_prop(operator="starts_with", value=123)]}]},
                ["cross_field.operator_requires_string_value"],
            ),
            (
                "not_starts_with_string_value",
                {"groups": [{"properties": [_person_prop(operator="not_starts_with", value="posthog")]}]},
                [],
            ),
            (
                "ends_with_string_value",
                {"groups": [{"properties": [_person_prop(operator="ends_with", value=".com")]}]},
                [],
            ),
            (
                "not_ends_with_string_value",
                {"groups": [{"properties": [_person_prop(operator="not_ends_with", value=".com")]}]},
                [],
            ),
        ]
    )
    def test_cross_field_rules(self, _name: str, filters: dict[str, Any], expected_rule_ids: list[str]) -> None:
        violations = collect_cross_field_violations(filters)
        assert sorted(violation.rule_id for violation in violations) == sorted(expected_rule_ids), violations

    def test_violation_paths_preserve_indices(self) -> None:
        filters = {
            "groups": [
                {"properties": []},
                {"properties": [_person_prop(), _person_prop(operator="regex", value=5)]},
            ]
        }
        violations = collect_cross_field_violations(filters)
        assert [violation.path for violation in violations] == ["groups[1].properties[1].value"]

    # Validated filters are stored and then served verbatim to SDKs, and the .NET and Java
    # clients type rollout percentages as int, so 100 must not come back as 100.0.
    @parameterized.expand(
        [
            ("int_stays_int", 100, 100, int),
            ("whole_float_narrows_to_int", 100.0, 100, int),
            ("fraction_stays_float", 33.33, 33.33, float),
            ("zero_stays_int", 0, 0, int),
        ]
    )
    def test_rollout_percentage_keeps_whole_numbers_as_ints(
        self, _name: str, stored: float, expected: float, expected_type: type
    ) -> None:
        serializer = FeatureFlagFiltersSerializer(
            data={
                "groups": [{"properties": [], "rollout_percentage": stored, "variant": None}],
                "multivariate": _multivariate(("a", stored)),
            },
            context={},
        )

        assert serializer.is_valid(), serializer.errors
        group_rollout = serializer.validated_data["groups"][0]["rollout_percentage"]
        variant_rollout = serializer.validated_data["multivariate"]["variants"][0]["rollout_percentage"]
        assert group_rollout == expected
        assert type(group_rollout) is expected_type
        assert type(variant_rollout) is expected_type

    def test_flatten_structural_errors_strips_indices_in_rule_id(self) -> None:
        errors = {
            "groups": [
                {},
                {"properties": [{}, {"key": [ErrorDetail("This field is required.", code="required")]}]},
            ]
        }
        violations = flatten_structural_errors(errors)
        assert violations == [
            Violation(
                rule_id="structural.groups[].properties[].key.required",
                path="groups[1].properties[1].key",
                message="This field is required.",
            )
        ]

    def test_flatten_structural_errors_handles_non_field_errors_and_int_keys(self) -> None:
        errors = {
            "groups": {
                "non_field_errors": [ErrorDetail('Expected a list of items but got type "str".', code="not_a_list")]
            },
            "payloads": {0: [ErrorDetail("bad", code="invalid")]},
        }
        rule_ids = {violation.rule_id for violation in flatten_structural_errors(errors)}
        assert rule_ids == {"structural.groups.not_a_list", "structural.payloads[].invalid"}

    @parameterized.expand([("none", None), ("list", []), ("string", "x")])
    def test_non_dict_filters_reported(self, _name: str, filters: Any) -> None:
        violations = collect_filters_violations(filters)
        assert [violation.rule_id for violation in violations] == ["structural.filters.not_a_dict"]

    def test_structural_failure_short_circuits_cross_field(self) -> None:
        filters = {
            "multivariate": _multivariate(("a", 50)),
            "payloads": {"b": "not json"},
        }
        rule_ids = [violation.rule_id for violation in collect_filters_violations(filters)]
        assert rule_ids == ["structural.payloads.invalid_payload_json"]

    def test_variant_rollout_sum_violation_message_hides_float_artifacts(self) -> None:
        violations = check_variant_rollout_sum({"multivariate": _multivariate(("a", 0.01), ("b", 64.04), ("c", 35))})

        assert violations[0].message == "Variant rollout percentages must sum to 100, got 99.05."

    def test_collect_filters_violations_end_to_end(self) -> None:
        structural = collect_filters_violations({"groups": [{"properties": [{"type": "person"}]}]})
        assert [violation.rule_id for violation in structural] == ["structural.groups[].properties[].key.required"]

        cross_field = collect_filters_violations({"multivariate": _multivariate(("a", 50))})
        assert [violation.rule_id for violation in cross_field] == ["cross_field.variant_rollout_sum_not_100"]

    def test_groups_non_empty_is_a_create_only_rule(self) -> None:
        # The POST/PATCH asymmetry is locked on #50084: stored/patched flags may have empty
        # groups, so the rule must stay out of CROSS_FIELD_CHECKS (and out of the audit).
        assert check_groups_non_empty_for_create not in CROSS_FIELD_CHECKS
        assert collect_cross_field_violations({"groups": []}) == []
        assert [violation.rule_id for violation in check_groups_non_empty_for_create({"groups": []})] == [
            "contextual.groups_empty_on_create"
        ]
        assert check_groups_non_empty_for_create({"groups": [{"properties": []}]}) == []

    def test_group_aggregated_types_are_the_complement_of_person_aggregation(self) -> None:
        assert set(FEATURE_FLAG_PROPERTY_TYPES) - set(PERSON_AGGREGATED_PROPERTY_TYPES) == {
            "group",
            "account_custom_property",
        }, (
            "services/mcp/src/tools/featureFlags/preserveGroupTargeting.ts encodes the person-aggregation rule as "
            "the complement of GROUP_AGGREGATED_PROPERTY_TYPES (in isPersonAggregatedType). A group-side type that "
            "slips through as person-aggregated lets that merge helper silently clear a flag's group targeting. If "
            "the new type belongs under person aggregation, add it to PERSON_AGGREGATED_PROPERTY_TYPES and the "
            "TypeScript needs no change. Otherwise add it to GROUP_AGGREGATED_PROPERTY_TYPES in the merge helper "
            "and cover it in services/mcp/tests/unit/preserve-group-targeting.test.ts, then update this assertion."
        )

    @parameterized.expand([("serde_guard", set()), ("structural", {"*"})])
    def test_property_type_rejection_detail_starts_with_the_property_path(
        self, _name: str, enforced_rules: set[str]
    ) -> None:
        filters = {
            "groups": [
                {"properties": [], "rollout_percentage": 100},
                {"properties": [{"key": "plan", "operator": "exact", "value": "pro"}], "rollout_percentage": 100},
            ]
        }
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            serializer = FeatureFlagSerializer(data={"filters": filters}, partial=True)
            assert not serializer.is_valid()
        assert str(serializer.errors["filters"][0]).startswith("groups[1].properties[0].type: "), (
            "services/mcp/src/tools/featureFlags/updateFeatureFlagHooks.ts matches this prefix "
            "(PROPERTY_REJECTION) to add a recovery step to the update-feature-flag error. "
            "If the prefix changes, update that regex and "
            "services/mcp/tests/unit/update-feature-flag-preserving-groups.test.ts, then this assertion."
        )


class TestRejectSerdeUnsafeFilters(SimpleTestCase):
    # The only cache-poisoning guard that runs while the enforcement switch is off, and the
    # structural tier shadows it once the switch is on, so it needs its own coverage: nothing
    # else in the suite exercises these rules.
    @parameterized.expand(
        [
            ("filters_not_dict", "not a dict"),
            ("agg_index_bool", {"aggregation_group_type_index": True}),
            ("agg_index_string", {"aggregation_group_type_index": "0"}),
            ("agg_index_over_i32", {"aggregation_group_type_index": 2**31}),
            ("early_exit_int", {"early_exit": 1}),
            ("feature_enrollment_string", {"feature_enrollment": "true"}),
            ("holdout_not_dict", {"holdout": []}),
            ("holdout_id_missing", {"holdout": {"exclusion_percentage": 10}}),
            ("holdout_id_over_i64", {"holdout": {"id": 2**63, "exclusion_percentage": 10}}),
            ("holdout_exclusion_missing", {"holdout": {"id": 1}}),
            ("holdout_exclusion_string", {"holdout": {"id": 1, "exclusion_percentage": "10"}}),
            ("groups_not_list", {"groups": {}}),
            ("group_not_dict", {"groups": ["x"]}),
            ("group_variant_int", {"groups": [{"variant": 1}]}),
            ("group_rollout_string", {"groups": [{"rollout_percentage": "50"}]}),
            ("group_rollout_bool", {"groups": [{"rollout_percentage": True}]}),
            ("group_rollout_nan", {"groups": [{"rollout_percentage": float("nan")}]}),
            ("group_rollout_over_100", {"groups": [{"rollout_percentage": 150}]}),
            ("group_agg_index_bool", {"groups": [{"aggregation_group_type_index": False}]}),
            ("group_agg_index_under_i32", {"groups": [{"aggregation_group_type_index": -(2**31) - 1}]}),
            ("properties_not_list", {"groups": [{"properties": {}}]}),
            ("property_not_dict", {"groups": [{"properties": ["x"]}]}),
            ("property_group_type_index_string", {"groups": [{"properties": [{"group_type_index": "1"}]}]}),
            ("property_group_type_index_over_i32", {"groups": [{"properties": [{"group_type_index": 2**31}]}]}),
            ("property_negation_string", {"groups": [{"properties": [{"negation": "false"}]}]}),
            ("property_operator_unknown", {"groups": [{"properties": [{"operator": "does not equal"}]}]}),
            ("property_operator_unhashable", {"groups": [{"properties": [{"operator": []}]}]}),
            ("property_type_unknown", {"groups": [{"properties": [{"key": "k", "type": "banana"}]}]}),
            ("property_type_not_string", {"groups": [{"properties": [{"key": "k", "type": 1}]}]}),
            # Rust has no `event` variant, so one of these fails the team's whole cached set.
            ("property_type_event", {"groups": [{"properties": [{"key": "k", "type": "event"}]}]}),
            # `behavioral` is a real insight filter type, but Rust flag matching has no variant
            # for it (it can't evaluate events history) — it must stay rejected here.
            ("property_type_behavioral", {"groups": [{"properties": [{"key": "$pageview", "type": "behavioral"}]}]}),
            ("property_type_missing", {"groups": [{"properties": [{"key": "k"}]}]}),
            ("property_empty", {"groups": [{"properties": [{}]}]}),
            ("property_key_missing", {"groups": [{"properties": [{"type": "person"}]}]}),
            ("property_key_null", {"groups": [{"properties": [{"key": None, "type": "person"}]}]}),
            ("property_key_bool", {"groups": [{"properties": [{"key": True, "type": "person"}]}]}),
            ("property_key_list", {"groups": [{"properties": [{"key": [], "type": "person"}]}]}),
            ("multivariate_not_dict", {"multivariate": []}),
            ("multivariate_variants_missing", {"multivariate": {}}),
            ("multivariate_variants_null", {"multivariate": {"variants": None}}),
            ("variants_not_list", {"multivariate": {"variants": {}}}),
            ("variant_not_dict", {"multivariate": {"variants": ["x"]}}),
            ("variant_rollout_null", {"multivariate": {"variants": [{"key": "a", "rollout_percentage": None}]}}),
            ("variant_key_missing", {"multivariate": {"variants": [{"rollout_percentage": 100}]}}),
            ("variant_key_not_string", {"multivariate": {"variants": [{"key": 1, "rollout_percentage": 100}]}}),
            (
                "variant_name_not_string",
                {"multivariate": {"variants": [{"key": "a", "name": 1, "rollout_percentage": 100}]}},
            ),
            ("payloads_not_dict", {"payloads": []}),
            ("payload_string_not_json", {"payloads": {"true": "not json"}}),
        ]
    )
    def test_rejects_what_poisons_the_flag_cache(self, _name: str, filters: Any) -> None:
        with self.assertRaises(serializers.ValidationError):
            _reject_serde_unsafe_filters(filters)

    @parameterized.expand(
        [
            ("empty", {}),
            ("alias_operator", {"groups": [{"properties": [{"key": "k", "type": "person", "operator": "min"}]}]}),
            # Rust deserializes person_metadata; the structural tier narrows to four types,
            # but that is a policy choice rather than something serde rejects.
            ("person_metadata_type", {"groups": [{"properties": [{"key": "k", "type": "person_metadata"}]}]}),
            ("operator_absent", {"groups": [{"properties": [{"key": "x", "type": "person"}]}]}),
            # deserialize_key accepts a JSON number and normalizes it to a string.
            ("numeric_key", {"groups": [{"properties": [{"key": 226357, "type": "flag"}]}]}),
            ("payload_dict_value", {"payloads": {"true": {"a": 1}}}),
            ("payload_nan_token", {"payloads": {"true": "NaN"}}),
            ("redacted_payload_sentinel", {"payloads": {"true": REDACTED_PAYLOAD_VALUE}}),
            ("holdout_exclusion_clamped_by_rust", {"holdout": {"id": 1, "exclusion_percentage": 150}}),
            (
                "well_formed",
                {
                    "groups": [
                        {
                            "properties": [{"key": "email", "type": "person", "operator": "icontains", "value": "@x"}],
                            "rollout_percentage": 50,
                        }
                    ],
                    "multivariate": {"variants": [{"key": "a", "rollout_percentage": 100}]},
                    "payloads": {"a": '"p"'},
                    "feature_enrollment": False,
                    "holdout": {"id": 1, "exclusion_percentage": 10},
                },
            ),
        ]
    )
    def test_accepts_what_master_accepted(self, _name: str, filters: Any) -> None:
        _reject_serde_unsafe_filters(filters)


def _variant_filters(*keys: str) -> dict[str, Any]:
    return {
        "groups": [{"properties": [], "rollout_percentage": 100}],
        "multivariate": _multivariate(*((key, 100 / len(keys)) for key in keys)),
    }


def _new_variant_serializer(key: str, stored_keys: list[str] | None) -> FeatureFlagSerializer:
    instance = FeatureFlag(filters=_variant_filters(*stored_keys)) if stored_keys is not None else None
    request = SimpleNamespace(method="POST" if instance is None else "PATCH")
    return FeatureFlagSerializer(
        instance, data={"filters": _variant_filters("control", key)}, partial=True, context={"request": request}
    )


class TestReservedVariantKey(SimpleTestCase):
    @parameterized.expand(
        [
            *(
                (f"{key or 'empty'}_{name}", key, enforced_rules, None)
                for key in (*FEATURE_FLAG_VARIANT_SENTINELS, "null", "")
                for name, enforced_rules in (("log_only", set()), ("full", {"*"}))
            ),
            *((f"{key or 'empty'}_added_on_update", key, set(), ["control"]) for key in ("null", "")),
            ("true_on_create", "true", set(), None),
            ("false_added_on_update", "false", set(), ["control"]),
            *(
                (f"{sentinel}_kept_on_update", sentinel, set(), ["control", sentinel])
                for sentinel in FEATURE_FLAG_VARIANT_SENTINELS
            ),
        ]
    )
    def test_reserved_key_is_rejected_as_a_variant_key(
        self, _name: str, key: str, enforced_rules: set[str], stored_keys: list[str] | None
    ) -> None:
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            serializer = _new_variant_serializer(key, stored_keys)
            assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == "reserved_variant_key"
        expected = (
            "Variant keys can't be empty. Enter a key for each variant."
            if key == ""
            else f'The variant key "{key}" is reserved. Choose another key.'
        )
        assert str(serializer.errors["filters"][0]) == expected

    @parameterized.expand(
        [
            ("uppercase_on_create", "NULL", {"*"}, None),
            ("title_case_on_create", "Null", {"*"}, None),
            ("null_kept_on_update", "null", {"*"}, ["control", "null"]),
            # A structural rule rejects a blank key under full enforcement. This case therefore runs log-only.
            ("empty_kept_on_update", "", set(), ["control", ""]),
        ]
    )
    def test_unreserved_key_is_accepted_as_a_variant_key(
        self, _name: str, key: str, enforced_rules: set[str], stored_keys: list[str] | None
    ) -> None:
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES=enforced_rules):
            serializer = _new_variant_serializer(key, stored_keys)
            # is_valid() would go on to the object-level validate(), which reads the team from the database.
            validated = serializer.validate_filters(serializer.initial_data["filters"])
        assert [variant["key"] for variant in validated["multivariate"]["variants"]] == ["control", key]

    @parameterized.expand([("list", ["$true"]), ("dict", {"key": "$true"})])
    def test_non_string_key_is_a_validation_error(self, _name: str, key: Any) -> None:
        filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "multivariate": {"variants": [{"key": key, "rollout_percentage": 100}]},
        }
        with override_settings(FEATURE_FLAG_FILTERS_ENFORCED_RULES={"*"}):
            serializer = FeatureFlagSerializer(data={"filters": filters}, partial=True)
            assert not serializer.is_valid()
        assert serializer.errors["filters"][0].code == "structural.multivariate.variants[].key.invalid"


class TestStringVariantKeyOnModelWrites(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "number",
                {"multivariate": {"variants": [{"key": "control"}, {"key": 1}]}},
                "multivariate.variants[1]",
                "save",
            ),
            (
                "missing",
                {"multivariate": {"variants": [{"rollout_percentage": 100}]}},
                "multivariate.variants[0]",
                "save",
            ),
            ("bare_string_variant", {"multivariate": {"variants": ["control"]}}, "multivariate.variants[0]", "save"),
            ("tuple_of_variants", {"multivariate": {"variants": ({"key": None},)}}, "multivariate.variants[0]", "save"),
            (
                "tuple_of_v2_rules",
                {"version": 2, "rules": ({"variants": ({"key": 1},)},)},
                "rules[0].variants[0]",
                "save",
            ),
            (
                "v2_experiment_rule",
                {"version": 2, "rules": [{"variants": [{"key": "a"}]}, {"variants": [{"key": None}]}]},
                "rules[1].variants[0]",
                "save",
            ),
            ("clean", {"multivariate": {"variants": [{"key": True}]}}, "multivariate.variants[0]", "clean"),
        ]
    )
    def test_non_string_variant_key_is_refused(self, _name: str, filters: Any, path: str, method: str) -> None:
        flag = FeatureFlag(key="flag", filters=filters)
        with self.assertRaises(ValidationError) as caught:
            getattr(flag, method)()
        assert caught.exception.message_dict == {"filters": [f"{path}.key must be a string."]}

    def test_a_v1_flag_ignores_a_stray_rules_list(self) -> None:
        FeatureFlag(key="flag", filters={"groups": [], "rules": [{"variants": [{"key": 1}]}]}).clean()


KEYLESS_VARIANT = {"rollout_percentage": 50}


class TestStringVariantKeyHeldByStoredFlag(BaseTest):
    def _stored_flag(self, held_variant: dict[str, Any] = KEYLESS_VARIANT) -> FeatureFlag:
        flag = FeatureFlag.objects.create(team=self.team, key="held")
        FeatureFlag.objects.filter(pk=flag.pk).update(
            filters={"multivariate": {"variants": [{"key": "control", "rollout_percentage": 50}, held_variant]}}
        )
        flag.refresh_from_db()
        return flag

    def test_a_save_that_keeps_the_stored_variant_succeeds(self) -> None:
        flag = self._stored_flag()
        flag.active = False
        flag.filters = {**flag.filters, "groups": [{"properties": [], "rollout_percentage": 100}]}
        flag.save()
        flag.refresh_from_db()
        assert (flag.active, flag.filters["multivariate"]["variants"][1]) == (False, KEYLESS_VARIANT)

    def test_restoring_a_soft_deleted_flag_that_holds_the_variant_succeeds(self) -> None:
        flag = self._stored_flag()
        FeatureFlag.objects_including_soft_deleted.filter(pk=flag.pk).update(deleted=True)
        flag.refresh_from_db()
        flag.deleted = False
        flag.save()
        flag.refresh_from_db()
        assert (flag.deleted, flag.filters["multivariate"]["variants"][1]) == (False, KEYLESS_VARIANT)

    def test_a_save_with_update_fields_as_an_iterator_writes_those_fields(self) -> None:
        flag = self._stored_flag()
        flag.active = False
        flag.save(update_fields=iter(["active"]))
        flag.refresh_from_db()
        assert flag.active is False

    @parameterized.expand(
        [
            ("new_number_key", KEYLESS_VARIANT, [KEYLESS_VARIANT, {"key": 5, "rollout_percentage": 0}], {}),
            (
                "new_number_key_filters_only_save",
                KEYLESS_VARIANT,
                [KEYLESS_VARIANT, {"key": 5, "rollout_percentage": 0}],
                {"update_fields": ["filters"]},
            ),
            ("second_copy_of_the_held_variant", KEYLESS_VARIANT, [KEYLESS_VARIANT, KEYLESS_VARIANT], {}),
            (
                "boolean_for_a_held_number",
                {"key": 1, "rollout_percentage": 50},
                [{"key": True, "rollout_percentage": 50}],
                {},
            ),
            (
                "float_for_a_held_integer",
                {"key": 1, "rollout_percentage": 50},
                [{"key": 1.0, "rollout_percentage": 50}],
                {},
            ),
        ]
    )
    def test_a_save_that_adds_a_variant_without_a_string_key_is_refused(
        self, _name: str, held_variant: dict[str, Any], written: list[dict[str, Any]], save_kwargs: dict[str, Any]
    ) -> None:
        flag = self._stored_flag(held_variant)
        flag.filters["multivariate"]["variants"] = [{"key": "control", "rollout_percentage": 50}, *written]
        with self.assertRaises(ValidationError) as caught:
            flag.save(**save_kwargs)
        refused = f"multivariate.variants[{len(written)}].key must be a string."
        assert caught.exception.message_dict == {"filters": [refused]}
