import re
import sys
import json
import hashlib
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jsonschema import Draft202012Validator, FormatChecker
from parameterized import parameterized

from products.feature_flags.backend import filters_validation
from products.feature_flags.backend.api.feature_flag import calculate_filter_size_bytes
from products.feature_flags.backend.facade import config_validation
from products.feature_flags.backend.facade.config_validation import (
    _COMMON_RULE_FIELDS,
    _EXPERIMENT_ONLY_FIELDS,
    _HOLDOUT_FIELDS,
    _PROPERTY_FIELDS,
    _ROLLOUT_RULE_FIELDS,
    _ROOT_FIELDS,
    _UUID as UUID_PATTERN,
    _VARIANT_FIELDS,
    ASSIGNMENT_ALGORITHM,
    MAX_OBJECT_DEPTH,
    MAX_PREDICATES_PER_RULE,
    MAX_RULES,
    MAX_SAFE_INTEGER,
    MAX_SEED_LENGTH,
    MAX_VARIANTS,
    MIN_VARIANTS,
    PERSON_ASSIGNMENT,
    PROPERTY_OPERATORS,
    PROPERTY_TYPES,
    RETURN_TYPES,
    ROLLOUT_MISS_POLICIES,
    RULE_TYPES,
    ConfigValidationError,
    Predicate,
    ValidatedConfig,
    ValidatedHoldout,
    ValidatedRule,
    ValidatedVariant,
    ValidationLimits,
    _encoded_size as config_size_bytes,
    canonical_value,
    validate_config,
)

# Vendored from the harness contract; SOURCE.json records the revision and digests.
CONTRACT_DIR = Path(__file__).parent / "fixtures" / "rules_v2_contract"
LIMITS = ValidationLimits(max_config_bytes=64 * 1024, max_metadata_bytes=1024)

TARGETED_ID = "11111111-1111-4111-8111-111111111111"
ROLLOUT_ID = "22222222-2222-4222-8222-222222222222"
EXPERIMENT_ID = "33333333-3333-4333-8333-333333333333"
SEED = "release-preview"
HOLDOUT_SEED = "release-preview-holdout"


def targeted(**overrides: Any) -> dict[str, Any]:
    return {
        "id": TARGETED_ID,
        "rule_type": "targeted_release",
        "targeting": {"properties": []},
        "value": True,
        **overrides,
    }


def rollout(**overrides: Any) -> dict[str, Any]:
    return {
        "id": ROLLOUT_ID,
        "rule_type": "percentage_rollout",
        "targeting": {"properties": []},
        "value": True,
        "rollout_percentage": 25,
        "on_rollout_miss": "continue",
        "assignment_algorithm": ASSIGNMENT_ALGORITHM,
        "seed": SEED,
        **overrides,
    }


def variants(*values: Any, weights: tuple[float, ...] = (50, 50)) -> list[dict[str, Any]]:
    keys = ("control", "test", "third")
    return [{"key": key, "weight": weight, "value": value} for key, weight, value in zip(keys, weights, values)]


def experiment(**overrides: Any) -> dict[str, Any]:
    return {
        "id": EXPERIMENT_ID,
        "rule_type": "experiment",
        "targeting": {"properties": []},
        "paused": False,
        "rollout_percentage": 100,
        "on_rollout_miss": "continue",
        "assignment_algorithm": ASSIGNMENT_ALGORITHM,
        "seed": SEED,
        "variants": variants(False, True),
        **overrides,
    }


def holdout(**overrides: Any) -> dict[str, Any]:
    return {"seed": HOLDOUT_SEED, "exclusion_percentage": 10, **overrides}


def person(**overrides: Any) -> dict[str, Any]:
    return {"key": "account_tier", "type": "person", "operator": "exact", "value": "preview", **overrides}


def config(*rules: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {"version": 2, "return_type": "boolean", "default_value": False, "rules": list(rules), **overrides}


def nested(depth: int, leaf: Any = True) -> dict[str, Any]:
    """An object ``depth`` containers deep, counting itself as level 1."""
    value: Any = {"leaf": leaf}
    for _ in range(depth - 1):
        value = {"child": value}
    return value


def without(document: dict[str, Any], key: str) -> dict[str, Any]:
    return {name: value for name, value in document.items() if name != key}


def errors_of(document: object, limits: ValidationLimits = LIMITS) -> list[tuple[str, str | None]]:
    with pytest.raises(ConfigValidationError) as exc_info:
        validate_config(document, limits=limits)
    return [(error.code, error.attr) for error in exc_info.value.errors]


def load_contract(relative: str) -> Any:
    with (CONTRACT_DIR / relative).open(encoding="utf-8") as handle:
        return json.load(handle)


MANIFEST = load_contract("manifest.json")
CONFIG_SCHEMA = load_contract("schemas/config.schema.json")
SCHEMA_VALIDATOR = Draft202012Validator(CONFIG_SCHEMA, format_checker=FormatChecker())
CONTRACT_FIXTURES = [entry for entry in MANIFEST["artifacts"] if entry["kind"] == "fixture"]


VALID_DOCUMENTS: list[tuple[str, dict[str, Any]]] = [
    ("empty_rules", config()),
    ("float_version_literal", config(version=2.0)),
    ("targeted_with_person_property", config(targeted(targeting={"properties": [person()]}))),
    ("targeted_without_operator", config(targeted(targeting={"properties": [person(operator=None, negation=None)]}))),
    ("targeted_false_value", config(targeted(value=False))),
    ("description_and_metadata", config(targeted(description="Preview accounts", metadata={"color": "blue"}))),
    ("unicode_description_and_metadata", config(targeted(description="Préview 🦔", metadata={"label": "🦔"}))),
    ("empty_metadata", config(targeted(metadata={}))),
    (
        "number_comparison_finite_boundaries",
        config(
            targeted(
                targeting={
                    "properties": [
                        person(operator="lt", value=sys.float_info.max),
                        person(operator="gt", value=-sys.float_info.max),
                        person(operator="lte", value=int(sys.float_info.max)),
                    ]
                }
            )
        ),
    ),
    (
        "metadata_finite_number_boundaries",
        config(targeted(metadata={"n": [int(sys.float_info.max), -int(sys.float_info.max), True, None, "1e400"]})),
    ),
    ("percentage_two_decimals", config(rollout(rollout_percentage=33.33))),
    ("percentage_zero", config(rollout(rollout_percentage=0))),
    ("percentage_hundred", config(rollout(rollout_percentage=100))),
    ("percentage_float_integer", config(rollout(rollout_percentage=25.0))),
    ("return_default", config(rollout(on_rollout_miss="return_default"))),
    ("explicit_person_assignment", config(rollout(assign_by=PERSON_ASSIGNMENT))),
    ("seed_max_length", config(rollout(seed="s" * MAX_SEED_LENGTH))),
    # gt, gte, lt and lte keep numbers; the text operators take strings and booleans.
    *[
        (
            f"{operator}_{name}",
            config(targeted(targeting={"properties": [person(operator=operator, value=value)]})),
        )
        for operator in ("gt", "gte", "lt", "lte")
        for name, value in [("integer", 7), ("integral_float", 7.0), ("negative_float", -1.5)]
    ],
    *[
        (
            f"{operator}_string_{name}",
            config(targeted(targeting={"properties": [person(operator=operator, value=value)]})),
        )
        for operator in ("gt", "gte", "lt", "lte")
        for name, value in [
            ("integer", "10"),
            ("plus_sign", "+5"),
            ("leading_point", ".5"),
            ("trailing_point", "5."),
            ("leading_zero", "07"),
            ("exponent", "-1.5E-3"),
            ("largest_finite_exponent", "1e308"),
        ]
    ],
    *[
        (name, config(targeted(targeting={"properties": [prop]})))
        for name, prop in [
            ("exact_boolean", person(value=True)),
            ("exact_empty_string", person(value="")),
            ("exact_strings_and_booleans", person(value=[True, "7"])),
            ("is_not_boolean", person(operator="is_not", value=False)),
            ("icontains_multi_empty", person(operator="icontains_multi", value=[])),
            ("is_set_null", person(operator="is_set", value=None)),
            ("is_not_set_absent", without(person(operator="is_not_set"), "value")),
        ]
    ],
    (
        "all_operator_value_shapes",
        config(
            targeted(
                targeting={
                    "properties": [
                        person(key="email", operator="icontains", value="@example.com"),
                        person(key="version", operator="semver_gte", value="1.2.3"),
                        person(key="version", operator="semver_wildcard", value="1.*"),
                        person(key="signup", operator="is_date_after", value="2024-01-01"),
                        person(key="seats", operator="gt", value=10),
                        person(key="seats", operator="lt", value="10"),
                        person(key="tags", operator="icontains_multi", value=["a", "b"]),
                        person(key="beta", operator="is_set"),
                        person(key="beta", operator="is_not_set", value=None),
                        person(key="plan", operator="exact", value=["pro", "team"], negation=True),
                        person(
                            key="plan",
                            operator="is_not",
                            value="free",
                            label="Plan",
                            cohort_name=None,
                            group_key_names=None,
                        ),
                    ]
                }
            )
        ),
    ),
    ("uncompilable_regex", config(targeted(targeting={"properties": [person(operator="regex", value="[")]}))),
    ("uncompilable_not_regex", config(targeted(targeting={"properties": [person(operator="not_regex", value="(")]}))),
    (
        "string_values",
        config(targeted(value="compact"), rollout(value="wide"), return_type="string", default_value="standard"),
    ),
    ("string_null_default", config(targeted(value="compact"), return_type="string", default_value=None)),
    # Readers accept the event-storage sentinels; only the writer reserves them.
    ("string_sentinels", config(targeted(value="$false"), return_type="string", default_value="$true")),
    ("number_values", config(targeted(value=1.25), rollout(value=-40), return_type="number", default_value=0)),
    (
        "number_safe_integer_bounds",
        config(
            targeted(value=MAX_SAFE_INTEGER), rollout(value=-MAX_SAFE_INTEGER), return_type="number", default_value=None
        ),
    ),
    (
        "object_values",
        config(
            targeted(value={"layout": "compact", "options": [1, True, None]}),
            rollout(value={}),
            return_type="object",
            default_value={"layout": "standard"},
        ),
    ),
    ("object_max_depth", config(targeted(value=nested(MAX_OBJECT_DEPTH)), return_type="object", default_value=None)),
    ("max_rules", config(*[targeted(id=f"00000000-0000-4000-8000-{index:012d}") for index in range(MAX_RULES)])),
    ("experiment_split", config(experiment())),
    ("experiment_paused_with_holdout", config(experiment(paused=True, holdout=holdout()))),
    (
        "experiment_partial_rollout_return_default",
        config(experiment(rollout_percentage=33.33, on_rollout_miss="return_default", assign_by=PERSON_ASSIGNMENT)),
    ),
    ("experiment_equal_values", config(experiment(variants=variants(True, True)))),
    (
        "experiment_two_decimal_weights",
        config(experiment(variants=variants(False, True, True, weights=(33.33, 33.33, 33.34)))),
    ),
    ("experiment_zero_weight", config(experiment(variants=variants(False, True, weights=(0, 100))))),
    (
        "experiment_max_variants",
        config(
            experiment(variants=[{"key": f"arm_{i}", "weight": 5, "value": i % 2 == 0} for i in range(MAX_VARIANTS)])
        ),
    ),
    ("experiment_holdout_bounds", config(experiment(holdout=holdout(exclusion_percentage=0.01)))),
    (
        "experiment_string_values",
        config(experiment(variants=variants("compact", "wide")), return_type="string", default_value=None),
    ),
    (
        "experiment_number_values",
        config(experiment(variants=variants(0, 12.5)), return_type="number", default_value=-1),
    ),
    (
        "experiment_object_values",
        config(experiment(variants=variants({}, {"columns": 2})), return_type="object", default_value=None),
    ),
    (
        "experiment_beside_other_rules",
        config(targeted(targeting={"properties": [person()]}), rollout(), experiment(holdout=holdout())),
    ),
    (
        "max_predicates",
        config(targeted(targeting={"properties": [person(key=f"k{i}") for i in range(MAX_PREDICATES_PER_RULE)]})),
    ),
]

INVALID_DOCUMENTS: list[tuple[str, object, list[tuple[str, str]]]] = [
    ("root_list", [], [("invalid", "filters")]),
    ("root_none", None, [("invalid", "filters")]),
    ("root_string", "{}", [("invalid", "filters")]),
    ("root_not_json", {**config(), "note": {1, 2}}, [("invalid", "filters")]),
    ("missing_version", without(config(), "version"), [("required", "filters.version")]),
    ("version_1", config(version=1), [("invalid", "filters.version")]),
    ("version_string", config(version="2"), [("invalid", "filters.version")]),
    ("version_bool", config(version=True), [("invalid", "filters.version")]),
    ("version_null", config(version=None), [("invalid", "filters.version")]),
    ("version_3", config(version=3), [("invalid", "filters.version")]),
    ("version_fraction", config(version=2.5), [("invalid", "filters.version")]),
    ("unknown_root_field", config(future=1), [("unknown_field", "filters.future")]),
    ("v1_groups", config(groups=[]), [("unknown_field", "filters.groups")]),
    (
        "v1_multivariate_and_payloads",
        config(multivariate=None, payloads={}),
        [("unknown_field", "filters.multivariate"), ("unknown_field", "filters.payloads")],
    ),
    ("missing_return_type", without(config(), "return_type"), [("required", "filters.return_type")]),
    ("return_type_unknown", config(return_type="json"), [("invalid", "filters.return_type")]),
    ("return_type_null", config(return_type=None), [("invalid", "filters.return_type")]),
    (
        "experiment_with_unknown_return_type",
        config(experiment(), return_type="json"),
        [("invalid", "filters.return_type")],
    ),
    ("string_empty_default", config(return_type="string", default_value=""), [("invalid", "filters.default_value")]),
    ("string_bool_default", config(return_type="string", default_value=True), [("invalid", "filters.default_value")]),
    (
        "string_empty_value",
        config(targeted(value=""), return_type="string", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "string_bool_value",
        config(targeted(value=True), return_type="string", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    ("number_bool_default", config(return_type="number", default_value=False), [("invalid", "filters.default_value")]),
    (
        "number_string_value",
        config(targeted(value="1.25"), return_type="number", default_value=0),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "number_above_safe_integer",
        config(rollout(value=MAX_SAFE_INTEGER + 1), return_type="number", default_value=0),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "number_below_safe_integer",
        config(return_type="number", default_value=-float(MAX_SAFE_INTEGER + 1)),
        [("invalid", "filters.default_value")],
    ),
    (
        "number_not_finite",
        config(targeted(value=float("inf")), return_type="number", default_value=0),
        [("invalid", "filters.rules[0].value")],
    ),
    ("object_string_default", config(return_type="object", default_value="{}"), [("invalid", "filters.default_value")]),
    (
        "object_array_value",
        config(targeted(value=[{"layout": "compact"}]), return_type="object", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "object_too_deep",
        config(targeted(value=nested(MAX_OBJECT_DEPTH + 1)), return_type="object", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "object_array_too_deep",
        config(targeted(value={"list": nested(MAX_OBJECT_DEPTH - 1, [])}), return_type="object", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "object_nested_number_above_safe_integer",
        config(targeted(value={"limit": [MAX_SAFE_INTEGER + 1]}), return_type="object", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    (
        "object_null_value",
        config(targeted(value=None), return_type="object", default_value=None),
        [("invalid", "filters.rules[0].value")],
    ),
    ("missing_default", without(config(), "default_value"), [("required", "filters.default_value")]),
    ("boolean_null_default", config(default_value=None), [("invalid", "filters.default_value")]),
    ("default_zero", config(default_value=0), [("invalid", "filters.default_value")]),
    ("default_one", config(default_value=1), [("invalid", "filters.default_value")]),
    ("default_string", config(default_value="true"), [("invalid", "filters.default_value")]),
    ("default_list", config(default_value=[]), [("invalid", "filters.default_value")]),
    (
        "group_assignment",
        config(aggregation_group_type_index=0),
        [("unsupported", "filters.aggregation_group_type_index")],
    ),
    (
        "group_index_string",
        config(aggregation_group_type_index="0"),
        [("invalid", "filters.aggregation_group_type_index")],
    ),
    (
        "group_index_null",
        config(aggregation_group_type_index=None),
        [("invalid", "filters.aggregation_group_type_index")],
    ),
    (
        "group_index_bool",
        config(aggregation_group_type_index=True),
        [("invalid", "filters.aggregation_group_type_index")],
    ),
    (
        "group_index_float",
        config(aggregation_group_type_index=1.0),
        [("invalid", "filters.aggregation_group_type_index")],
    ),
    ("missing_rules", without(config(), "rules"), [("required", "filters.rules")]),
    ("rules_object", config(rules={}), [("invalid", "filters.rules")]),
    ("rules_null", config(rules=None), [("invalid", "filters.rules")]),
    (
        "too_many_rules",
        config(*[targeted(id=f"00000000-0000-4000-8000-{i:012d}") for i in range(MAX_RULES + 1)]),
        [("limit_exceeded", "filters.rules")],
    ),
    ("rule_number", config(rules=[1]), [("invalid", "filters.rules[0]")]),
    ("rule_null", config(rules=[None]), [("invalid", "filters.rules[0]")]),
    ("missing_rule_type", config(without(targeted(), "rule_type")), [("required", "filters.rules[0].rule_type")]),
    ("removed_rule_type", config(targeted(rule_type="variant_rollout")), [("invalid", "filters.rules[0].rule_type")]),
    ("rule_type_null", config(targeted(rule_type=None)), [("invalid", "filters.rules[0].rule_type")]),
    ("rule_type_list", config(targeted(rule_type=["targeted_release"])), [("invalid", "filters.rules[0].rule_type")]),
    (
        "experiment_rule_with_targeted_fields",
        config(targeted(rule_type="experiment")),
        [
            ("unknown_field", "filters.rules[0].value"),
            ("required", "filters.rules[0].rollout_percentage"),
            ("required", "filters.rules[0].on_rollout_miss"),
            ("required", "filters.rules[0].assignment_algorithm"),
            ("required", "filters.rules[0].seed"),
            ("required", "filters.rules[0].paused"),
            ("required", "filters.rules[0].variants"),
        ],
    ),
    ("experiment_id", config(experiment(experiment_id=42)), [("unknown_field", "filters.rules[0].experiment_id")]),
    (
        "null_experiment_id",
        config(experiment(experiment_id=None)),
        [("unknown_field", "filters.rules[0].experiment_id")],
    ),
    ("missing_paused", config(without(experiment(), "paused")), [("required", "filters.rules[0].paused")]),
    ("paused_null", config(experiment(paused=None)), [("invalid", "filters.rules[0].paused")]),
    (
        "experiment_missing_seed",
        config(without(experiment(), "seed")),
        [("required", "filters.rules[0].seed")],
    ),
    ("experiment_group_assign_by", config(experiment(assign_by="group")), [("invalid", "filters.rules[0].assign_by")]),
    ("missing_variants", config(without(experiment(), "variants")), [("required", "filters.rules[0].variants")]),
    ("variants_object", config(experiment(variants={})), [("invalid", "filters.rules[0].variants")]),
    (
        "one_variant",
        config(experiment(variants=variants(True, weights=(100,)))),
        [("invalid", "filters.rules[0].variants")],
    ),
    (
        "too_many_variants",
        config(experiment(variants=[{"key": f"arm_{i}", "weight": 5, "value": True} for i in range(MAX_VARIANTS + 1)])),
        [("limit_exceeded", "filters.rules[0].variants")],
    ),
    (
        "variant_not_object",
        config(experiment(variants=[1, 2])),
        [("invalid", "filters.rules[0].variants[0]"), ("invalid", "filters.rules[0].variants[1]")],
    ),
    (
        "duplicate_variant_keys",
        config(experiment(variants=[{**variant, "key": "control"} for variant in variants(False, True)])),
        [("not_unique", "filters.rules[0].variants[1].key")],
    ),
    (
        "variant_key_characters",
        config(experiment(variants=[variants(False, True)[0], {**variants(False, True)[1], "key": "test.v2"}])),
        [("invalid", "filters.rules[0].variants[1].key")],
    ),
    (
        "variant_unknown_field",
        config(experiment(variants=[variants(False, True)[0], {**variants(False, True)[1], "name": "Test"}])),
        [("unknown_field", "filters.rules[0].variants[1].name")],
    ),
    (
        "variant_value_type",
        config(experiment(variants=variants(False, "true"))),
        [("invalid", "filters.rules[0].variants[1].value")],
    ),
    (
        "variant_null_value",
        config(experiment(variants=variants(False, None))),
        [("invalid", "filters.rules[0].variants[1].value")],
    ),
    (
        "variant_missing_weight",
        config(experiment(variants=[variants(False, True)[0], without(variants(False, True)[1], "weight")])),
        [("required", "filters.rules[0].variants[1].weight")],
    ),
    (
        "variant_weight_three_decimals",
        config(experiment(variants=variants(False, True, weights=(33.333, 66.667)))),
        [("invalid", "filters.rules[0].variants[0].weight"), ("invalid", "filters.rules[0].variants[1].weight")],
    ),
    (
        "variant_weights_below_100",
        config(experiment(variants=variants(False, True, True, weights=(33.33, 33.33, 33.33)))),
        [("invalid", "filters.rules[0].variants")],
    ),
    (
        "variant_weights_above_100",
        config(experiment(variants=variants(False, True, weights=(50.01, 50)))),
        [("invalid", "filters.rules[0].variants")],
    ),
    ("experiment_with_value", config(experiment(value=True)), [("unknown_field", "filters.rules[0].value")]),
    ("holdout_id", config(experiment(holdout=holdout(id=7))), [("unknown_field", "filters.rules[0].holdout.id")]),
    (
        "null_holdout_id",
        config(experiment(holdout=holdout(id=None))),
        [("unknown_field", "filters.rules[0].holdout.id")],
    ),
    ("holdout_list", config(experiment(holdout=[])), [("invalid", "filters.rules[0].holdout")]),
    (
        "holdout_missing_seed",
        config(experiment(holdout=without(holdout(), "seed"))),
        [("required", "filters.rules[0].holdout.seed")],
    ),
    (
        "holdout_unknown_field",
        config(experiment(holdout=holdout(name="x"))),
        [("unknown_field", "filters.rules[0].holdout.name")],
    ),
    (
        "holdout_three_decimals",
        config(experiment(holdout=holdout(exclusion_percentage=5.555))),
        [("invalid", "filters.rules[0].holdout.exclusion_percentage")],
    ),
    (
        "holdout_above_maximum",
        config(experiment(holdout=holdout(exclusion_percentage=100.5))),
        [("invalid", "filters.rules[0].holdout.exclusion_percentage")],
    ),
    (
        "rollout_with_experiment_fields",
        config(rollout(paused=False, variants=[])),
        [("unknown_field", "filters.rules[0].paused"), ("unknown_field", "filters.rules[0].variants")],
    ),
    (
        "unknown_rule_field",
        config(targeted(implicit_default=False)),
        [("unknown_field", "filters.rules[0].implicit_default")],
    ),
    (
        "targeted_with_rollout_fields",
        config(targeted(rollout_percentage=25, seed=SEED)),
        [("unknown_field", "filters.rules[0].rollout_percentage"), ("unknown_field", "filters.rules[0].seed")],
    ),
    (
        "targeted_with_experiment_fields",
        config(targeted(paused=False, variants=[], holdout=None)),
        [
            ("unknown_field", "filters.rules[0].paused"),
            ("unknown_field", "filters.rules[0].variants"),
            ("unknown_field", "filters.rules[0].holdout"),
        ],
    ),
    ("missing_id", config(without(targeted(), "id")), [("required", "filters.rules[0].id")]),
    ("id_not_uuid", config(targeted(id="rule-1")), [("invalid", "filters.rules[0].id")]),
    ("id_with_trailing_newline", config(targeted(id=TARGETED_ID + "\n")), [("invalid", "filters.rules[0].id")]),
    (
        "id_without_hyphens",
        config(targeted(id="11111111111141118111111111111111")),
        [("invalid", "filters.rules[0].id")],
    ),
    ("id_braced", config(targeted(id="{11111111-1111-4111-8111-111111111111}")), [("invalid", "filters.rules[0].id")]),
    ("id_number", config(targeted(id=1)), [("invalid", "filters.rules[0].id")]),
    ("duplicate_ids", config(targeted(), rollout(id=TARGETED_ID)), [("not_unique", "filters.rules[1].id")]),
    ("missing_targeting", config(without(targeted(), "targeting")), [("required", "filters.rules[0].targeting")]),
    ("targeting_list", config(targeted(targeting=[])), [("invalid", "filters.rules[0].targeting")]),
    (
        "targeting_without_properties",
        config(targeted(targeting={})),
        [("required", "filters.rules[0].targeting.properties")],
    ),
    (
        "targeting_unknown_field",
        config(targeted(targeting={"properties": [], "rollout_percentage": 50})),
        [("unknown_field", "filters.rules[0].targeting.rollout_percentage")],
    ),
    (
        "properties_object",
        config(targeted(targeting={"properties": {}})),
        [("invalid", "filters.rules[0].targeting.properties")],
    ),
    (
        "too_many_properties",
        config(targeted(targeting={"properties": [person(key=f"k{i}") for i in range(MAX_PREDICATES_PER_RULE + 1)]})),
        [("limit_exceeded", "filters.rules[0].targeting.properties")],
    ),
    (
        "property_number",
        config(targeted(targeting={"properties": [1]})),
        [("invalid", "filters.rules[0].targeting.properties[0]")],
    ),
    (
        "property_unknown_field",
        config(targeted(targeting={"properties": [person(future=1)]})),
        [("unknown_field", "filters.rules[0].targeting.properties[0].future")],
    ),
    (
        "property_missing_key",
        config(targeted(targeting={"properties": [without(person(), "key")]})),
        [("required", "filters.rules[0].targeting.properties[0].key")],
    ),
    (
        "property_empty_key",
        config(targeted(targeting={"properties": [person(key="")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].key")],
    ),
    (
        "property_numeric_key",
        config(targeted(targeting={"properties": [person(key=1)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].key")],
    ),
    (
        "property_missing_type",
        config(targeted(targeting={"properties": [without(person(), "type")]})),
        [("required", "filters.rules[0].targeting.properties[0].type")],
    ),
    (
        "property_unknown_type",
        config(targeted(targeting={"properties": [person(type="event")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].type")],
    ),
    (
        "cohort_property",
        config(targeted(targeting={"properties": [{"key": "id", "type": "cohort", "value": 7, "operator": "in"}]})),
        [("unsupported", "filters.rules[0].targeting.properties[0].type")],
    ),
    (
        "flag_property",
        config(
            targeted(
                targeting={
                    "properties": [{"key": "12", "type": "flag", "value": True, "operator": "flag_evaluates_to"}]
                }
            )
        ),
        [("unsupported", "filters.rules[0].targeting.properties[0].type")],
    ),
    (
        "group_property",
        config(targeted(targeting={"properties": [person(type="group", group_type_index=0)]})),
        [("unsupported", "filters.rules[0].targeting.properties[0].type")],
    ),
    (
        "operator_alias",
        config(targeted(targeting={"properties": [person(operator="min", value=1)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].operator")],
    ),
    (
        "operator_unknown",
        config(targeted(targeting={"properties": [person(operator="contains")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].operator")],
    ),
    (
        "operator_list",
        config(targeted(targeting={"properties": [person(operator=["exact"])]})),
        [("invalid", "filters.rules[0].targeting.properties[0].operator")],
    ),
    (
        "operator_cohort_only",
        config(targeted(targeting={"properties": [person(operator="in", value=[1])]})),
        [("invalid", "filters.rules[0].targeting.properties[0].operator")],
    ),
    (
        "operator_flag_only",
        config(targeted(targeting={"properties": [person(operator="flag_evaluates_to", value=True)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].operator")],
    ),
    (
        "date_value",
        config(targeted(targeting={"properties": [person(operator="is_date_before", value="not a date")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "string_operator_number",
        config(targeted(targeting={"properties": [person(operator="icontains", value=1)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "regex_null",
        config(targeted(targeting={"properties": [person(operator="regex", value=None)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "prefix_operator_list",
        config(targeted(targeting={"properties": [person(operator="starts_with", value=["a"])]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "numeric_operator_list",
        config(targeted(targeting={"properties": [person(operator="gte", value=[])]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "numeric_operator_bool",
        config(targeted(targeting={"properties": [person(operator="gt", value=True)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    *[
        (
            f"numeric_operator_{name}",
            config(targeted(targeting={"properties": [person(operator=operator, value=value)]})),
            [("invalid", "filters.rules[0].targeting.properties[0].value")],
        )
        for name, operator, value in [
            ("text", "gt", "abc"),
            ("infinity", "lt", "Infinity"),
            ("overflow", "lt", "1e999"),
            ("trailing_newline", "gt", "5\n"),
        ]
    ],
    (
        "list_operator_string",
        config(targeted(targeting={"properties": [person(operator="icontains_multi", value="a")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "semver_not_a_version",
        config(targeted(targeting={"properties": [person(operator="semver_gt", value="not-a-version")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "semver_number",
        config(targeted(targeting={"properties": [person(operator="semver_eq", value=1)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    (
        "exact_nested_infinity",
        config(targeted(targeting={"properties": [person(value=[1, {"n": float("inf")}])]})),
        [("invalid", "filters.rules[0].targeting.properties[0].value")],
    ),
    *[
        (
            name,
            config(targeted(targeting={"properties": [person(value=value)]})),
            [("invalid", "filters.rules[0].targeting.properties[0].value")],
        )
        for name, value in [
            ("exact_huge_integer", 10**400),
            ("exact_negative_huge_integer", -(10**400)),
            ("exact_integer_above_binary64_range", int(sys.float_info.max) + 1),
            ("exact_integer_below_binary64_range", -int(sys.float_info.max) - 1),
            ("exact_array_huge_integer", [10**400]),
            ("exact_object_nested_huge_integer", {"n": [1, {"n": -(10**400)}]}),
        ]
    ],
    (
        "person_with_group_type_index",
        config(targeted(targeting={"properties": [person(group_type_index=0)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].group_type_index")],
    ),
    (
        "negation_string",
        config(targeted(targeting={"properties": [person(negation="yes")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].negation")],
    ),
    (
        "label_number",
        config(targeted(targeting={"properties": [person(label=1)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].label")],
    ),
    (
        "cohort_name_number",
        config(targeted(targeting={"properties": [person(cohort_name=1)]})),
        [("invalid", "filters.rules[0].targeting.properties[0].cohort_name")],
    ),
    (
        "group_key_names_string",
        config(targeted(targeting={"properties": [person(group_key_names="org")]})),
        [("invalid", "filters.rules[0].targeting.properties[0].group_key_names")],
    ),
    (
        "group_key_names_non_string_value",
        config(targeted(targeting={"properties": [person(group_key_names={"org": 1})]})),
        [("invalid", "filters.rules[0].targeting.properties[0].group_key_names")],
    ),
    ("description_null", config(targeted(description=None)), [("invalid", "filters.rules[0].description")]),
    ("description_number", config(targeted(description=1)), [("invalid", "filters.rules[0].description")]),
    ("description_high_surrogate", config(targeted(description="\ud800")), [("invalid", "filters")]),
    ("description_low_surrogate", config(targeted(description="\udfff")), [("invalid", "filters")]),
    ("metadata_list", config(targeted(metadata=[])), [("invalid", "filters.rules[0].metadata")]),
    ("metadata_string", config(targeted(metadata="x")), [("invalid", "filters.rules[0].metadata")]),
    ("metadata_surrogate_key", config(targeted(metadata={"nested": {"\ud800": "value"}})), [("invalid", "filters")]),
    ("metadata_nan", config(targeted(metadata={"n": float("nan")})), [("invalid", "filters.rules[0].metadata")]),
    *[
        (name, config(targeted(metadata={"n": value})), [("invalid", "filters.rules[0].metadata")])
        for name, value in [
            ("metadata_huge_integer", 10**400),
            ("metadata_negative_huge_integer", -(10**400)),
            ("metadata_integer_above_binary64_range", int(sys.float_info.max) + 1),
            ("metadata_integer_below_binary64_range", -int(sys.float_info.max) - 1),
            ("metadata_array_huge_integer", [10**400]),
            ("metadata_object_nested_huge_integer", {"n": [1, {"n": -(10**400)}]}),
        ]
    ],
    (
        "metadata_too_large",
        config(targeted(metadata={"blob": "x" * 2000})),
        [("limit_exceeded", "filters.rules[0].metadata")],
    ),
    ("missing_value", config(without(targeted(), "value")), [("required", "filters.rules[0].value")]),
    ("value_null", config(targeted(value=None)), [("invalid", "filters.rules[0].value")]),
    ("value_zero", config(rollout(value=0)), [("invalid", "filters.rules[0].value")]),
    ("value_one", config(targeted(value=1)), [("invalid", "filters.rules[0].value")]),
    ("value_string", config(targeted(value="true")), [("invalid", "filters.rules[0].value")]),
    (
        "missing_rollout_percentage",
        config(without(rollout(), "rollout_percentage")),
        [("required", "filters.rules[0].rollout_percentage")],
    ),
    ("rollout_bool", config(rollout(rollout_percentage=True)), [("invalid", "filters.rules[0].rollout_percentage")]),
    ("rollout_string", config(rollout(rollout_percentage="25")), [("invalid", "filters.rules[0].rollout_percentage")]),
    ("rollout_null", config(rollout(rollout_percentage=None)), [("invalid", "filters.rules[0].rollout_percentage")]),
    (
        "rollout_nan",
        config(rollout(rollout_percentage=float("nan"))),
        [("invalid", "filters.rules[0].rollout_percentage")],
    ),
    (
        "rollout_infinity",
        config(rollout(rollout_percentage=float("inf"))),
        [("invalid", "filters.rules[0].rollout_percentage")],
    ),
    ("rollout_negative", config(rollout(rollout_percentage=-1)), [("invalid", "filters.rules[0].rollout_percentage")]),
    (
        "rollout_above_maximum",
        config(rollout(rollout_percentage=100.01)),
        [("invalid", "filters.rules[0].rollout_percentage")],
    ),
    (
        "rollout_three_decimals",
        config(rollout(rollout_percentage=33.333)),
        [("invalid", "filters.rules[0].rollout_percentage")],
    ),
    (
        "rollout_tiny_fraction",
        config(rollout(rollout_percentage=1e-7)),
        [("invalid", "filters.rules[0].rollout_percentage")],
    ),
    (
        "missing_miss_policy",
        config(without(rollout(), "on_rollout_miss")),
        [("required", "filters.rules[0].on_rollout_miss")],
    ),
    ("unknown_miss_policy", config(rollout(on_rollout_miss="stop")), [("invalid", "filters.rules[0].on_rollout_miss")]),
    ("null_miss_policy", config(rollout(on_rollout_miss=None)), [("invalid", "filters.rules[0].on_rollout_miss")]),
    (
        "missing_algorithm",
        config(without(rollout(), "assignment_algorithm")),
        [("required", "filters.rules[0].assignment_algorithm")],
    ),
    (
        "unknown_algorithm",
        config(rollout(assignment_algorithm="md5")),
        [("invalid", "filters.rules[0].assignment_algorithm")],
    ),
    ("missing_seed", config(without(rollout(), "seed")), [("required", "filters.rules[0].seed")]),
    ("empty_seed", config(rollout(seed="")), [("invalid", "filters.rules[0].seed")]),
    ("seed_too_long", config(rollout(seed="s" * (MAX_SEED_LENGTH + 1))), [("invalid", "filters.rules[0].seed")]),
    ("seed_number", config(rollout(seed=123)), [("invalid", "filters.rules[0].seed")]),
    ("seed_null", config(rollout(seed=None)), [("invalid", "filters.rules[0].seed")]),
    ("group_assign_by", config(rollout(assign_by="group")), [("invalid", "filters.rules[0].assign_by")]),
    ("null_assign_by", config(rollout(assign_by=None)), [("invalid", "filters.rules[0].assign_by")]),
]


class TestValidateConfig:
    @parameterized.expand(VALID_DOCUMENTS)
    def test_admitted_documents_validate_and_match_the_canonical_schema(
        self, _name: str, document: dict[str, Any]
    ) -> None:
        snapshot = deepcopy(document)
        validated = validate_config(document, limits=LIMITS)
        assert [rule.id for rule in validated.rules] == [rule["id"] for rule in document["rules"]]
        assert document == snapshot
        # Admission is narrower than the contract, never wider: everything accepted here is schema-valid.
        assert not list(SCHEMA_VALIDATOR.iter_errors(document))

    @parameterized.expand(INVALID_DOCUMENTS)
    def test_rejected_documents_report_deterministic_field_errors(
        self, _name: str, document: object, expected: list[tuple[str, str]]
    ) -> None:
        snapshot = deepcopy(document) if isinstance(document, dict | list) else document
        assert errors_of(document) == expected
        assert errors_of(document) == expected
        if isinstance(document, dict | list):
            assert document == snapshot

    @parameterized.expand(
        [
            ("metadata", lambda deep: config(targeted(metadata={"note": deep})), "filters.rules[0].metadata"),
            (
                "property_value",
                lambda deep: config(targeted(targeting={"properties": [person(value=deep)]})),
                "filters.rules[0].targeting.properties[0].value",
            ),
        ]
    )
    def test_deeply_nested_values_are_a_field_error_not_a_crash(self, _name: str, build: Any, attr: str) -> None:
        # Nesting past the recursion limit stays a few KB, so no byte limit catches it first.
        deep: Any = 1
        for _ in range(2000):
            deep = [deep]
        assert errors_of(build(deep), ValidationLimits(max_config_bytes=64 * 1024, max_metadata_bytes=64 * 1024)) == [
            ("invalid", attr)
        ]

    def test_errors_are_collected_in_a_fixed_order(self) -> None:
        document = {**without(config(targeted(id="bad")), "default_value"), "future": 1}
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(document, limits=LIMITS)
        assert [(error.code, error.attr) for error in exc_info.value.errors] == [
            ("unknown_field", "filters.future"),
            ("required", "filters.default_value"),
            ("invalid", "filters.rules[0].id"),
        ]
        assert str(exc_info.value) == "filters.future: Unknown field."

    def test_unsupported_family_is_reported_before_shape_of_its_values(self) -> None:
        # The unsupported family is reported first. The rule value is still checked against the boolean return type.
        document = config(targeted(value=1), aggregation_group_type_index=0)
        assert errors_of(document) == [
            ("unsupported", "filters.aggregation_group_type_index"),
            ("invalid", "filters.rules[0].value"),
        ]

    @parameterized.expand(
        [
            ("boolean", True, True, "true", "true"),
            ("string", "compact", "compact", '"compact"', '"compact"'),
            ("number", 1.0, -0.0, "1", "0"),
            ("object", {"b": [1.0, True], "a": "ü"}, {"b": [1.0, True]}, '{"a":"ü","b":[1,true]}', '{"b":[1,true]}'),
        ]
    )
    def test_values_are_canonical_json_so_equal_json_values_compare_equal(
        self, return_type: str, value: Any, default: Any, canonical: str, canonical_default: str
    ) -> None:
        validated = validate_config(
            config(targeted(value=value), return_type=return_type, default_value=default), limits=LIMITS
        )
        assert validated.rules[0].value == canonical
        assert validated.default_value == canonical_default
        assert canonical_value(True) != canonical_value(1)
        assert canonical_value({"n": 1}) == canonical_value({"n": 1.0}) != canonical_value({"n": True})

    @parameterized.expand(
        [
            ("boolean", 1, "Must be true or false", "Must be true or false."),
            ("string", "", "Must be a non-empty string", "Must be a non-empty string, or null."),
            *[
                (return_type, invalid, message, f"{message}, or null.")
                for return_type, invalid, message in [
                    ("number", "1", "Must be a number from -9007199254740991 to 9007199254740991"),
                    (
                        "object",
                        [],
                        "Must be an object at most 20 levels deep with numbers from -9007199254740991 to 9007199254740991",
                    ),
                ]
            ],
        ]
    )
    def test_value_errors_name_the_type_and_allow_null_only_for_a_non_boolean_default(
        self, return_type: str, invalid: Any, message: str, default_message: str
    ) -> None:
        document = config(targeted(value=invalid), return_type=return_type, default_value=invalid)
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(document, limits=LIMITS)
        assert [(error.attr, error.detail) for error in exc_info.value.errors] == [
            ("filters.default_value", default_message),
            ("filters.rules[0].value", f"{message}."),
        ]

    def test_a_boolean_default_is_true_or_false_and_other_defaults_may_be_null(self) -> None:
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(config(default_value=None), limits=LIMITS)
        assert [(error.attr, error.detail) for error in exc_info.value.errors] == [
            ("filters.default_value", "Must be true or false.")
        ]
        for return_type in ("string", "number", "object"):
            validated = validate_config(config(return_type=return_type, default_value=None), limits=LIMITS)
            assert validated.default_value is None

    @parameterized.expand(
        [
            # Mirrors the semver cases of the flags service's parser test in rust/feature-flags/tests/test_config_v2.rs.
            *[
                (operator, value, True)
                for operator, value in [
                    ("semver_eq", "1.2.3"),
                    ("semver_eq", " 1.2.3 "),
                    ("semver_tilde", "1.2"),
                    ("semver_wildcard", "1.2.*"),
                    ("semver_eq", "01.2.3-rc.1"),
                    ("semver_eq", "1.2.3-alpha+build.01"),
                    ("semver_eq", "18446744073709551615.0.0"),
                ]
            ],
            *[
                (operator, value, False)
                for operator, value in [
                    ("semver_eq", "1.2.3.4"),
                    ("semver_tilde", "1.2.3.4"),
                    ("semver_wildcard", "1.2.3.4.*"),
                    ("semver_eq", "1.2.3-"),
                    ("semver_eq", "1.2.3-01"),
                    ("semver_eq", "1.2.3-a_b"),
                    ("semver_eq", "1_0.2.3"),
                    ("semver_eq", "18446744073709551616.0.0"),
                    ("semver_eq", "1.2.3+meta"),
                    ("semver_eq", "v1.2.3"),
                    ("semver_eq", "+1.2.3"),
                    ("semver_eq", "1. 2.3"),
                    ("semver_eq", "1.+2.3"),
                ]
            ],
        ]
    )
    def test_semver_values_are_the_ones_the_flags_service_parses(
        self, operator: str, value: str, accepted: bool
    ) -> None:
        document = config(targeted(targeting={"properties": [person(operator=operator, value=value)]}))
        if accepted:
            validate_config(document, limits=LIMITS)
        else:
            assert errors_of(document) == [("invalid", "filters.rules[0].targeting.properties[0].value")]

    def test_v1_only_fields_name_the_format_clash(self) -> None:
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(config(groups=[], future=1), limits=LIMITS)
        details = {error.attr: error.detail for error in exc_info.value.errors}
        assert "version 1" in details["filters.groups"]
        assert details["filters.future"] == "Unknown field."

    def test_configuration_byte_limit_is_checked_first(self) -> None:
        limits = ValidationLimits(max_config_bytes=80, max_metadata_bytes=1024)
        assert errors_of(config(targeted(rule_type="nonsense")), limits) == [("limit_exceeded", "filters")]
        assert validate_config(config(), limits=limits).rules == ()

    @parameterized.expand([("zero", 0), ("negative", -1), ("bool", True), ("string", "1"), ("float", 1.5)])
    def test_limits_must_be_positive_integers(self, _name: str, limit: object) -> None:
        with pytest.raises(ValueError):
            ValidationLimits(max_config_bytes=limit, max_metadata_bytes=1)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ValidationLimits(max_config_bytes=1, max_metadata_bytes=limit)  # type: ignore[arg-type]

    def test_validated_representation_carries_the_evaluated_fields(self) -> None:
        document = config(
            targeted(
                targeting={
                    "properties": [
                        person(operator=None, negation=None),
                        person(key="beta", operator="is_set", value=None),
                    ]
                }
            ),
            rollout(rollout_percentage=33.33, assign_by=PERSON_ASSIGNMENT, metadata={"note": "x"}),
        )
        validated = validate_config(document, limits=LIMITS)
        assert validated == ValidatedConfig(
            default_value="false",
            rules=(
                ValidatedRule(
                    id=TARGETED_ID,
                    rule_type="targeted_release",
                    predicates=frozenset(
                        {
                            Predicate(key="account_tier", operator="exact", value='"preview"', negation=False),
                            Predicate(key="beta", operator="is_set", value="null", negation=False),
                        }
                    ),
                    value="true",
                ),
                ValidatedRule(
                    id=ROLLOUT_ID,
                    rule_type="percentage_rollout",
                    predicates=frozenset(),
                    value="true",
                    rollout_percentage=Decimal("33.33"),
                    on_rollout_miss="continue",
                    seed=SEED,
                ),
            ),
        )
        assert validated.rules[1].rollout_percentage == Decimal("33.33")
        assert SEED not in repr(validated)

    def test_validated_experiment_rule_carries_its_split_without_seeds(self) -> None:
        document = config(
            experiment(
                paused=True,
                rollout_percentage=80.5,
                variants=variants("compact", "compact", weights=(33.33, 66.67)),
                holdout=holdout(exclusion_percentage=12.5),
            ),
            return_type="string",
            default_value=None,
        )
        (rule,) = validate_config(document, limits=LIMITS).rules
        assert rule == ValidatedRule(
            id=EXPERIMENT_ID,
            rule_type="experiment",
            predicates=frozenset(),
            value=None,
            rollout_percentage=Decimal("80.5"),
            on_rollout_miss="continue",
            seed=SEED,
            paused=True,
            variants=(
                ValidatedVariant(key="control", weight=Decimal("33.33"), value='"compact"'),
                ValidatedVariant(key="test", weight=Decimal("66.67"), value='"compact"'),
            ),
            holdout=ValidatedHoldout(exclusion_percentage=Decimal("12.5"), seed=HOLDOUT_SEED),
        )
        assert SEED not in repr(rule) and HOLDOUT_SEED not in repr(rule)

    @parameterized.expand([("explicit", {"negation": True}), ("omitted", {})])
    def test_predicates_are_canonical_across_equivalent_spellings(self, _name: str, extra: dict[str, Any]) -> None:
        plain = validate_config(config(targeted(targeting={"properties": [person(**extra)]})), limits=LIMITS)
        spelled = validate_config(
            config(targeted(targeting={"properties": [person(negation=extra.get("negation", None), label="Tier")]})),
            limits=LIMITS,
        )
        assert plain.rules[0].predicates == spelled.rules[0].predicates


TEXT_OPERATORS = (
    "exact",
    "is_not",
    "icontains",
    "not_icontains",
    "icontains_multi",
    "not_icontains_multi",
    "starts_with",
    "not_starts_with",
    "ends_with",
    "not_ends_with",
    "regex",
    "not_regex",
)
VALUE_PATH = "filters.rules[0].targeting.properties[0].value"
TEXT_NUMBER_DETAIL = 'This operator compares text, so send a number as a string, such as "7".'


def _as_text(value: Any) -> Any:
    """The value with each number replaced by the JSON text the flags service compares."""
    if isinstance(value, list):
        return [_as_text(item) for item in value]
    return json.dumps(value) if isinstance(value, int | float) and not isinstance(value, bool) else value


class TestTextFilterValues:
    @parameterized.expand(
        [
            ("exact_integer", person(value=7), [""]),
            ("exact_integral_float", person(value=7.0), [""]),
            ("exact_without_operator", without(person(value=7), "operator"), [""]),
            ("exact_null_operator", person(operator=None, value=7), [""]),
            ("exact_list_items", person(value=["41", 42, True, 43.5]), ["[1]", "[3]"]),
            ("is_not_number", person(operator="is_not", value=-1.5), [""]),
            ("is_not_list_item", person(operator="is_not", value=[7]), ["[0]"]),
            ("icontains_multi_item", person(operator="icontains_multi", value=["a", 7]), ["[1]"]),
            ("not_icontains_multi_item", person(operator="not_icontains_multi", value=[0]), ["[0]"]),
            *[
                (f"{operator}_number", person(operator=operator, value=7), [""])
                for operator in TEXT_OPERATORS
                if operator not in ("exact", "is_not", "icontains_multi", "not_icontains_multi")
            ],
        ]
    )
    def test_a_number_is_rejected_and_its_text_is_accepted(
        self, _name: str, prop: dict[str, Any], rejected: list[str]
    ) -> None:
        assert errors_of(config(targeted(targeting={"properties": [prop]}))) == [
            ("invalid", f"{VALUE_PATH}{suffix}") for suffix in rejected
        ]
        validate_config(
            config(targeted(targeting={"properties": [{**prop, "value": _as_text(prop["value"])}]})), limits=LIMITS
        )

    @parameterized.expand([("scalar", 7, VALUE_PATH), ("list_item", ["7", 7], f"{VALUE_PATH}[1]")])
    def test_the_error_says_to_send_the_number_as_a_string(self, _name: str, value: Any, attr: str) -> None:
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(config(targeted(targeting={"properties": [person(value=value)]})), limits=LIMITS)
        assert [(error.attr, error.detail) for error in exc_info.value.errors] == [(attr, TEXT_NUMBER_DETAIL)]

    @parameterized.expand(
        [
            ("exact_null", person(value=None), [""]),
            ("exact_absent", without(person(), "value"), [""]),
            ("exact_null_without_operator", {"key": "plan", "type": "person"}, [""]),
            ("is_not_object", person(operator="is_not", value={"plan": "pro"}), [""]),
            ("exact_empty_list", person(value=[]), [""]),
            ("exact_nested_list_item", person(value=["pro", ["team"]]), ["[1]"]),
            ("exact_object_item", person(value=[{"plan": "pro"}]), ["[0]"]),
            ("exact_null_item", person(value=["pro", None]), ["[1]"]),
            ("icontains_multi_boolean_item", person(operator="icontains_multi", value=["a", True]), ["[1]"]),
            (
                "not_icontains_multi_null_item",
                person(operator="not_icontains_multi", value=[None, ["a"]]),
                ["[0]", "[1]"],
            ),
            ("icontains_null", person(operator="icontains", value=None), [""]),
            ("gt_null", person(operator="gt", value=None), [""]),
            ("is_date_after_number", person(operator="is_date_after", value=20240101), [""]),
            ("is_date_exact_null", person(operator="is_date_exact", value=None), [""]),
        ]
    )
    def test_other_value_shapes_are_rejected(self, _name: str, prop: dict[str, Any], rejected: list[str]) -> None:
        assert errors_of(config(targeted(targeting={"properties": [prop]}))) == [
            ("invalid", f"{VALUE_PATH}{suffix}") for suffix in rejected
        ]

    @parameterized.expand(
        [
            ("exact", person(value=None), VALUE_PATH, "Must be a string, a boolean or a non-empty array of them."),
            ("exact_item", person(value=["a", None]), f"{VALUE_PATH}[1]", "Must be a string or a boolean."),
            ("multi_item", person(operator="icontains_multi", value=[False]), f"{VALUE_PATH}[0]", "Must be a string."),
            # A scalar is not an array; sending the number's text would still be rejected, so the detail says so.
            ("multi_number", person(operator="icontains_multi", value=7), VALUE_PATH, "Must be an array."),
            ("not_multi_number", person(operator="not_icontains_multi", value=7.5), VALUE_PATH, "Must be an array."),
            ("multi_string", person(operator="icontains_multi", value="7"), VALUE_PATH, "Must be an array."),
            ("exact_nan", person(value=float("nan")), VALUE_PATH, "Must be a finite number."),
            (
                "omitted_operator_nan",
                without(person(value=float("nan")), "operator"),
                VALUE_PATH,
                "Must be a finite number.",
            ),
            (
                "null_operator_infinity",
                person(operator=None, value=float("inf")),
                VALUE_PATH,
                "Must be a finite number.",
            ),
            ("is_set_nan", person(operator="is_set", value=float("nan")), VALUE_PATH, "Must be a finite number."),
        ]
    )
    def test_shape_errors_name_the_accepted_types(
        self, _name: str, prop: dict[str, Any], attr: str, detail: str
    ) -> None:
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(config(targeted(targeting={"properties": [prop]})), limits=LIMITS)
        assert [(error.attr, error.detail) for error in exc_info.value.errors] == [(attr, detail)]

    def test_config_version_1_still_takes_numbers_on_text_operators(self) -> None:
        properties = [
            {"key": "app_build", "type": "person", "operator": operator, "value": value}
            for operator, value in [
                ("exact", 7),
                ("is_not", [7, "8"]),
                ("icontains_multi", [7, True]),
                (None, 7.0),
                ("exact", None),
                ("is_date_after", 20240101),
            ]
        ]
        assert filters_validation.collect_filters_violations({"groups": [{"properties": properties}]}) == []


NUMERIC_DETAIL = 'Must be a number, or a string that holds a finite decimal number such as "7.5".'


class TestNumericComparisonStrings:
    @parameterized.expand(
        [
            # Python's float() reads each of these as a number.
            ("leading_space", " 7"),
            ("trailing_space", "7 "),
            ("trailing_newline", "7\n"),
            ("underscore", "1_000"),
            ("arabic_indic_digit", "\u0663"),
            ("fullwidth_digit", "\uff17"),
            ("inf", "inf"),
            ("signed_infinity", "-Infinity"),
            ("nan", "NaN"),
            ("overflow", "1e999"),
            ("negative_overflow", "-1e309"),
            ("empty", ""),
            ("text", "abc"),
            ("hexadecimal", "0x10"),
            ("sign_only", "-"),
            ("point_only", "."),
            ("exponent_without_digits", "1e"),
            ("exponent_without_mantissa", "e5"),
            ("two_points", "1.2.3"),
            ("fractional_exponent", "1e5.5"),
            ("two_signs", "+-5"),
        ]
    )
    def test_a_string_that_is_not_a_finite_decimal_number_is_rejected(self, _name: str, value: str) -> None:
        for operator in ("gt", "gte", "lt", "lte"):
            with pytest.raises(ConfigValidationError) as exc_info:
                validate_config(
                    config(targeted(targeting={"properties": [person(operator=operator, value=value)]})), limits=LIMITS
                )
            assert [(error.attr, error.detail) for error in exc_info.value.errors] == [(VALUE_PATH, NUMERIC_DETAIL)]

    @parameterized.expand([("boolean", True), ("list", ["7"]), ("null", None)])
    def test_a_value_of_another_type_gets_the_same_detail(self, _name: str, value: Any) -> None:
        with pytest.raises(ConfigValidationError) as exc_info:
            validate_config(
                config(targeted(targeting={"properties": [person(operator="gt", value=value)]})), limits=LIMITS
            )
        assert [(error.attr, error.detail) for error in exc_info.value.errors] == [(VALUE_PATH, NUMERIC_DETAIL)]


def _contract_path(instance_path: str, expected: dict[str, Any]) -> str:
    attr = "filters" + re.sub(r"/(\d+)", r"[\1]", instance_path).replace("/", ".")
    # Upstream writes the field name in `message_contains` for these two keywords,
    # so it is the missing or unknown field's path segment. Other keywords carry prose (`2 was expected`).
    if expected["keyword"] in ("required", "additionalProperties"):
        attr += "." + expected["message_contains"]
    return attr


def _admitted_family(document: dict[str, Any]) -> bool:
    raw_rules = document.get("rules")
    rules: list[dict[str, Any]] = (
        [rule for rule in raw_rules if isinstance(rule, dict)] if isinstance(raw_rules, list) else []
    )
    properties: list[dict[str, Any]] = [
        prop
        for rule in rules
        if isinstance(rule.get("targeting"), dict)
        for prop in rule["targeting"].get("properties", [])
        if isinstance(prop, dict)
    ]
    return "aggregation_group_type_index" not in document and all(prop.get("type") == "person" for prop in properties)


class TestReleasedContract:
    def test_vendored_contract_is_intact(self) -> None:
        source = load_contract("SOURCE.json")
        vendored = {
            path.relative_to(CONTRACT_DIR).as_posix(): path
            for path in CONTRACT_DIR.rglob("*")
            if path.is_file() and path.name != "SOURCE.json"
        }
        assert set(vendored) == set(source["files"])
        for relative, path in vendored.items():
            assert hashlib.sha256(path.read_bytes()).hexdigest() == source["files"][relative], relative
        assert {entry["path"] for entry in CONTRACT_FIXTURES} <= set(vendored)
        assert MANIFEST["contract"]["version"] == source["contract_version"]

    def test_literals_agree_with_the_released_registry(self) -> None:
        registry = load_contract("registries/literals.json")
        assert PROPERTY_OPERATORS == set(registry["property_operators"])
        assert set(PROPERTY_TYPES) == set(registry["property_types"])
        assert set(ROLLOUT_MISS_POLICIES) == set(registry["rollout_miss_policies"])
        assert [ASSIGNMENT_ALGORITHM] == registry["assignment_algorithms"]
        assert [PERSON_ASSIGNMENT] == registry["assignment_targets"]
        assert MAX_RULES == CONFIG_SCHEMA["properties"]["rules"]["maxItems"]
        assert MAX_PREDICATES_PER_RULE == CONFIG_SCHEMA["$defs"]["targeting"]["properties"]["properties"]["maxItems"]
        assert MAX_SEED_LENGTH == CONFIG_SCHEMA["$defs"]["seed"]["maxLength"]
        assert UUID_PATTERN.pattern == CONFIG_SCHEMA["$defs"]["uuid"]["pattern"]
        safe_number = CONFIG_SCHEMA["$defs"]["safeNumber"]
        assert (safe_number["minimum"], safe_number["maximum"]) == (-MAX_SAFE_INTEGER, MAX_SAFE_INTEGER)
        assert set(RETURN_TYPES) == {entry["value"] for entry in registry["return_types"]}
        assert set(RULE_TYPES) == {entry["value"] for entry in registry["rule_types"]}
        assert "numeric_string_finite" in {entry["id"] for entry in registry["semantic_constraints"]}
        (numeric_string,) = [
            value["pattern"]
            for entry in CONFIG_SCHEMA["$defs"]["propertyFilter"]["allOf"]
            if "pattern" in (value := entry.get("then", {}).get("properties", {}).get("value", {}))
        ]
        assert config_validation._NUMERIC_STRING.pattern == numeric_string

    def test_field_name_sets_agree_with_the_released_schema(self) -> None:
        defs = CONFIG_SCHEMA["$defs"]
        assert _ROOT_FIELDS == set(CONFIG_SCHEMA["properties"])
        assert _COMMON_RULE_FIELDS == set(defs["targetedReleaseRule"]["properties"])
        assert _COMMON_RULE_FIELDS | _ROLLOUT_RULE_FIELDS == set(defs["percentageRolloutRule"]["properties"])
        assert (_COMMON_RULE_FIELDS - {"value"}) | _ROLLOUT_RULE_FIELDS | _EXPERIMENT_ONLY_FIELDS == set(
            defs["experimentRule"]["properties"]
        )
        assert _VARIANT_FIELDS == set(defs["variant"]["properties"])
        assert _HOLDOUT_FIELDS == set(defs["holdout"]["properties"])
        variant_list = defs["experimentRule"]["properties"]["variants"]
        assert (MIN_VARIANTS, MAX_VARIANTS) == (variant_list["minItems"], variant_list["maxItems"])
        assert _PROPERTY_FIELDS == set(defs["propertyFilter"]["properties"])

    def test_operator_tables_match_the_v1_cross_field_tier(self) -> None:
        # Repeated rather than imported (that module is the v1 tier), so nothing else keeps them equal.
        assert config_validation._DATE_OPERATORS == filters_validation.DATE_OPERATORS
        assert config_validation._STRING_VALUE_OPERATORS == filters_validation.STRING_VALUE_OPERATORS
        assert config_validation._NUMERIC_COMPARISON_OPERATORS == filters_validation.NUMERIC_COMPARISON_OPERATORS
        assert config_validation._LIST_VALUE_OPERATORS == filters_validation.LIST_VALUE_OPERATORS

    def test_size_check_measures_the_same_bytes_as_the_v1_limit(self) -> None:
        document = config(targeted(targeting={"properties": [person(value="ø")]}, metadata={"note": "x"}))
        assert config_size_bytes(document) == calculate_filter_size_bytes(document)

    @parameterized.expand([(entry["fixture_id"], entry) for entry in CONTRACT_FIXTURES if entry["expected"] == "valid"])
    def test_canonical_fixtures_are_never_relabelled_as_malformed(self, _name: str, entry: dict[str, Any]) -> None:
        document = load_contract(entry["path"])
        if _admitted_family(document):
            validate_config(document, limits=LIMITS)
            return
        # Schema-valid documents outside the admitted family are refused for that reason alone.
        assert {code for code, _ in errors_of(document)} == {"unsupported"}

    @parameterized.expand(
        [(entry["fixture_id"], entry) for entry in CONTRACT_FIXTURES if entry["expected"] == "invalid"]
    )
    def test_schema_invalid_fixtures_are_rejected(self, _name: str, entry: dict[str, Any]) -> None:
        document = load_contract(entry["path"])
        errors = errors_of(document)
        if _admitted_family(document):
            expected_attr = _contract_path(entry["expected_failure"]["instance_path"], entry["expected_failure"])
            # A value is one field here, so a failure the schema locates inside it is reported on the value.
            assert any(
                code != "unsupported" and (attr == expected_attr or expected_attr.startswith(f"{attr}."))
                for code, attr in errors
            ), (
                errors,
                expected_attr,
            )
        else:
            assert errors
