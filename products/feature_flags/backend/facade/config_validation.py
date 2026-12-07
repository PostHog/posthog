"""Strict validation of a complete config version 2 candidate document.

Boundary: a complete canonical candidate (the document a writer is about to persist, with
server-assigned rule ids and seeds already resolved) plus explicit limits from the trusted
caller -> ``validate_config`` -> ``ValidatedConfig``, the evaluated fields the rule warning
detectors read, or ``ConfigValidationError`` carrying every field error in a fixed order
(root fields, then each rule's fields in rule order), so the same document always yields
the same list. Nothing here reads or writes the database, assigns ids or seeds, checks
permissions, or mutates the input: a validated config says the document is well formed
and admitted, not that the caller may store it. The cache builders call this too, so it
should admit exactly what the flags service's parser admits; restrictions on what a writer
may store live in ``config_writes.check_writer_rules``. The later trusted write path resolves
request input into the final document, calls ``rule_warnings.review_config`` (which
validates through this module and reports warnings) and persists under the existing row
lock. No production caller exists yet.

Admitted family: person-assigned flags of every return type with targeted_release,
percentage_rollout and experiment rules whose targeting uses person properties. An experiment
rule names no Experiment (an Experiment points at its rule by rule id) and may carry a holdout
that belongs to the rule. Everything else the published contract describes (group assignment,
cohort/group/flag properties) is rejected with the ``unsupported`` code, so a canonical
fixture is never relabelled as malformed and no partially checked document is accepted. Shape
errors use the other codes. The canonical shape is the harness config schema in contract
package 6.0.0; the semantic constraints (unique rule ids and variant keys, two decimal places,
weights totalling 100, byte limits) come from its literal registry.
"""

import re
import sys
import json
import math
from collections.abc import Callable, Mapping
from dataclasses import field
from decimal import Decimal
from typing import Any, Literal, TypeGuard, get_args

from posthog.hogql.property import parse_semver

from posthog.dataclasses import frozen
from posthog.models.property.property import SEMVER_OPERATORS, STRING_PREFIX_SUFFIX_OPERATORS
from posthog.models.property.relative_date import determine_parsed_date_for_property_matching

from products.feature_flags.backend.facade.config import (
    FlagReturnType,
    RuleType,
    detect_config_format,
    experiment_rule_paused,
)
from products.feature_flags.backend.types import PropertyFilterType

MAX_RULES = 100
MAX_PREDICATES_PER_RULE = 100
MAX_SEED_LENGTH = 400
MAX_PERCENTAGE_DECIMALS = 2
MAX_SAFE_INTEGER = 2**53 - 1
MAX_OBJECT_DEPTH = 20
MIN_VARIANTS = 2
MAX_VARIANTS = 20

ConfigErrorCode = Literal["required", "invalid", "unknown_field", "not_unique", "unsupported", "limit_exceeded"]
RolloutMissPolicy = Literal["continue", "return_default"]

RETURN_TYPES: tuple[str, ...] = get_args(FlagReturnType)
RULE_TYPES: tuple[str, ...] = get_args(RuleType)
# Rule types that assign by hash: they carry a rollout and a server-owned seed.
RANDOMIZED_RULE_TYPES: tuple[str, ...] = ("percentage_rollout", "experiment")
ROLLOUT_MISS_POLICIES: tuple[RolloutMissPolicy, ...] = get_args(RolloutMissPolicy)
ASSIGNMENT_ALGORITHM = "sha1_60_v1"
PERSON_ASSIGNMENT = "person"
PROPERTY_TYPES: tuple[str, ...] = tuple(PropertyFilterType)
# The contract's closed operator set. It has no aliases: a canonical document stores the
# operator the evaluator reads, so the v1 ``min``/``max`` spellings are invalid here.
PROPERTY_OPERATORS: frozenset[str] = frozenset(
    {
        "exact",
        "is_not",
        "icontains",
        "not_icontains",
        "icontains_multi",
        "not_icontains_multi",
        "regex",
        "not_regex",
        "gt",
        "gte",
        "lt",
        "lte",
        "is_set",
        "is_not_set",
        "is_date_exact",
        "is_date_after",
        "is_date_before",
        "in",
        "not_in",
        "flag_evaluates_to",
    }
    | set(STRING_PREFIX_SUFFIX_OPERATORS)
    | set(SEMVER_OPERATORS)
)
# Operator/value shapes mirror the v1 cross-field tier (filters_validation.py) so a property
# the v1 evaluator would reject is rejected here too. That module is the v1 tier (it imports
# the v1 serializer), so the table is repeated rather than coupling this validator to it.
_DATE_OPERATORS = frozenset({"is_date_exact", "is_date_after", "is_date_before"})
_STRING_VALUE_OPERATORS = frozenset({"regex", "not_regex", "icontains", "not_icontains"}) | set(
    STRING_PREFIX_SUFFIX_OPERATORS
)
_NUMERIC_COMPARISON_OPERATORS = frozenset({"gt", "gte", "lt", "lte"})
_LIST_VALUE_OPERATORS = frozenset({"icontains_multi", "not_icontains_multi"})
_NON_PERSON_OPERATORS = frozenset({"in", "not_in", "flag_evaluates_to"})
# Config version 2 is stricter than the v1 tier for these. The flags service compares their value or list item as JSON
# text, so a number would match by how it is spelled (`7` matches "7", `7.0` does not); a v2 document stores that text
# as a string. `exact` and `is_not` also take booleans, and every list is flat.
_EXACT_OPERATORS = frozenset({"exact", "is_not"})
# The `_multi` operators are left out: a scalar there is "Must be an array.", and `_list_item_errors` names a number
# inside the list.
_TEXT_COMPARISON_OPERATORS = _EXACT_OPERATORS | _STRING_VALUE_OPERATORS
_TEXT_NUMBER_DETAIL = 'This operator compares text, so send a number as a string, such as "7".'
# The contract schema's syntax for a gt, gte, lt or lte string. Python's `$` also matches before a final newline, so it
# is checked with `fullmatch`; `float` alone would also read spaces, underscores, Unicode digits, "inf" and "nan".
_NUMERIC_STRING = re.compile(r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$")
_NUMERIC_DETAIL = 'Must be a number, or a string that holds a finite decimal number such as "7.5".'

_ROOT_FIELDS = frozenset({"version", "return_type", "default_value", "rules", "aggregation_group_type_index"})
# v1-only top-level keys a v2 document must never carry.
_V1_ONLY_ROOT_FIELDS = frozenset(
    {
        "groups",
        "multivariate",
        "payloads",
        "super_groups",
        "holdout_groups",
        "holdout",
        "feature_enrollment",
        "early_exit",
        "bucketing_identifier",
    }
)
_COMMON_RULE_FIELDS = frozenset({"id", "rule_type", "targeting", "description", "metadata", "value"})
_ROLLOUT_RULE_FIELDS = frozenset({"rollout_percentage", "on_rollout_miss", "assignment_algorithm", "seed", "assign_by"})
_EXPERIMENT_ONLY_FIELDS = frozenset({"paused", "variants", "holdout"})
_RULE_FIELDS: dict[str, frozenset[str]] = {
    "targeted_release": _COMMON_RULE_FIELDS,
    "percentage_rollout": _COMMON_RULE_FIELDS | _ROLLOUT_RULE_FIELDS,
    "experiment": (_COMMON_RULE_FIELDS - {"value"}) | _ROLLOUT_RULE_FIELDS | _EXPERIMENT_ONLY_FIELDS,
}
_VARIANT_FIELDS = frozenset({"key", "weight", "value"})
_HOLDOUT_FIELDS = frozenset({"seed", "exclusion_percentage"})
_VARIANT_KEY = re.compile(r"^[a-zA-Z0-9_-]+$")
_PROPERTY_FIELDS = frozenset(
    {"key", "value", "type", "operator", "group_type_index", "negation", "cohort_name", "group_key_names", "label"}
)
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
# SemVer 2.0.0, as the flags service's semver parser reads it; numbers are unsigned 64-bit.
_STRICT_SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_MAX_SEMVER_NUMBER = 2**64 - 1


@frozen
class ConfigError:
    code: ConfigErrorCode
    # Presentation text. Never carries property values, seeds or metadata: the path in
    # ``attr`` identifies the field and the code identifies the problem.
    detail: str
    # Dotted path from the flag's ``filters`` field, e.g. ``filters.rules[2].seed``; None for a repeated key.
    attr: str | None


class ConfigValidationError(ValueError):
    def __init__(self, errors: list[ConfigError]) -> None:
        first = errors[0]
        super().__init__(first.detail if first.attr is None else f"{first.attr}: {first.detail}")
        self.errors = tuple(errors)


@frozen
class ValidationLimits:
    """Deployment limits the trusted caller supplies; the validator invents none.

    ``max_config_bytes`` is the per-flag filters limit the v1 write path already enforces
    (``settings.MAX_FEATURE_FLAG_FILTER_SIZE_BYTES``). ``max_metadata_bytes`` bounds one
    rule's opaque ``metadata`` object; the contract requires a bound but no production
    value is decided yet, so it is required here rather than defaulted.
    """

    max_config_bytes: int
    max_metadata_bytes: int

    def __post_init__(self) -> None:
        for name in ("max_config_bytes", "max_metadata_bytes"):
            limit = getattr(self, name)
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                raise ValueError(f"{name} must be a positive integer")


@frozen
class Predicate:
    """One person-property targeting condition in the canonical form the detectors compare.

    Two rules whose predicate sets are equal target the same population; a rule whose set
    is a superset of another's targets a subset of it. The operator ``None`` reads as
    ``exact`` and the value is stored as canonical JSON text so the predicate is hashable.
    """

    key: str
    operator: str
    value: str
    negation: bool


@frozen
class ValidatedVariant:
    key: str
    weight: Decimal
    value: str  # canonical JSON text, see ``canonical_value``


@frozen
class ValidatedHoldout:
    """A holdout that belongs to its rule; it has no id of its own."""

    exclusion_percentage: Decimal
    seed: str = field(repr=False)


@frozen
class ValidatedRule:
    id: str
    rule_type: RuleType
    predicates: frozenset[Predicate]
    value: str | None  # canonical JSON text, see ``canonical_value``; None for an experiment rule
    rollout_percentage: Decimal | None = None
    on_rollout_miss: RolloutMissPolicy | None = None
    # Assignment seeds must not reach logs or tracebacks; the detectors only compare them.
    seed: str | None = field(default=None, repr=False)
    paused: bool = False
    variants: tuple[ValidatedVariant, ...] = ()
    holdout: ValidatedHoldout | None = None


@frozen
class ValidatedConfig:
    """An admitted person-assigned config; the family is fixed, so only the evaluated fields vary."""

    default_value: str | None  # canonical JSON text; None is the null default of a non-boolean flag
    rules: tuple[ValidatedRule, ...]  # stored order, which is evaluation order


def validate_config(document: object, *, limits: ValidationLimits) -> ValidatedConfig:
    """Validate a complete canonical candidate; raise ``ConfigValidationError`` otherwise.

    Deterministic, side-effect free and bounded by the byte limit, which is checked before
    anything else is read. The document is not modified.
    """
    errors: list[ConfigError] = []
    if not isinstance(document, Mapping):
        raise ConfigValidationError([ConfigError(code="invalid", detail="Must be an object.", attr="filters")])
    size = _encoded_size(document)
    if size is None:
        raise ConfigValidationError([ConfigError(code="invalid", detail="Must be a JSON document.", attr="filters")])
    if size > limits.max_config_bytes:
        raise ConfigValidationError(
            [ConfigError(code="limit_exceeded", detail="The configuration is too large.", attr="filters")]
        )

    if "version" not in document:
        errors.append(_required("filters.version"))
    elif detect_config_format(document).kind != "v2":
        errors.append(ConfigError(code="invalid", detail="Must be config version 2.", attr="filters.version"))
    for name in document:
        if name in _ROOT_FIELDS:
            continue
        v1_detail = "Config version 1 fields are not allowed in a config version 2 document."
        errors.append(_unknown_field(f"filters.{name}", v1_detail if name in _V1_ONLY_ROOT_FIELDS else None))

    value_check = None
    if _field(document, "return_type", "filters", errors, _one_of(RETURN_TYPES)):
        value_check = _VALUE_CHECKS[document["return_type"]]
    if "default_value" not in document:
        errors.append(_required("filters.default_value"))
    elif value_check is not None:
        accepts, detail = value_check
        default = document["default_value"]
        # A boolean flag's default is true or false; the other return types may delegate to the caller with null.
        nullable = document["return_type"] != "boolean"
        if not (accepts(default) or (nullable and default is None)):
            detail = f"{detail.removesuffix('.')}, or null." if nullable else detail
            errors.append(ConfigError(code="invalid", detail=detail, attr="filters.default_value"))
    if _field(document, "aggregation_group_type_index", "filters", errors, (_is_int, "Must be an integer."), False):
        errors.append(
            ConfigError(
                code="unsupported",
                detail="Group-assigned flags are not available yet.",
                attr="filters.aggregation_group_type_index",
            )
        )

    rules: list[ValidatedRule] = []
    if _field(document, "rules", "filters", errors, _ARRAY_CHECK):
        if len(document["rules"]) > MAX_RULES:
            errors.append(
                ConfigError(
                    code="limit_exceeded", detail=f"At most {MAX_RULES} rules are allowed.", attr="filters.rules"
                )
            )
        else:
            seen_ids: set[str] = set()
            for index, rule in enumerate(document["rules"]):
                validated = _validate_rule(rule, f"filters.rules[{index}]", value_check, limits, errors)
                if validated is None:
                    continue
                if validated.id in seen_ids:
                    errors.append(
                        ConfigError(
                            code="not_unique", detail="Rule ids must be unique.", attr=f"filters.rules[{index}].id"
                        )
                    )
                seen_ids.add(validated.id)
                rules.append(validated)

    if errors:
        raise ConfigValidationError(errors)
    default = document["default_value"]
    return ValidatedConfig(default_value=None if default is None else canonical_value(default), rules=tuple(rules))


def canonical_value(value: object) -> str:
    """JSON text that is equal for two values exactly when they are equal JSON values.

    Plain Python equality is not JSON equality (``True == 1``) and objects are unhashable,
    so validated values carry this form. Integral floats print as integers, so ``1.0`` and
    ``-0.0`` read as ``1`` and ``0``.
    """
    return json.dumps(_integral_floats_as_ints(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _integral_floats_as_ints(value: object) -> object:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, Mapping):
        return {key: _integral_floats_as_ints(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_integral_floats_as_ints(item) for item in value]
    return value


def _validate_rule(
    rule: object, path: str, value_check: "_Check | None", limits: ValidationLimits, errors: list[ConfigError]
) -> ValidatedRule | None:
    if not isinstance(rule, Mapping):
        errors.append(ConfigError(code="invalid", detail="Must be an object.", attr=path))
        return None
    if not _field(rule, "rule_type", path, errors, _one_of(RULE_TYPES)):
        return None
    rule_type = rule["rule_type"]
    for name in rule:
        if name not in _RULE_FIELDS[rule_type]:
            errors.append(_unknown_field(f"{path}.{name}", _UNKNOWN_RULE_FIELD_DETAILS.get((rule_type, name))))

    before = len(errors)
    _field(rule, "id", path, errors, (lambda v: isinstance(v, str) and bool(_UUID.fullmatch(v)), "Must be a UUID."))
    predicates = _validate_targeting(rule, path, errors)
    _field(rule, "description", path, errors, (lambda v: isinstance(v, str), "Must be a string."), False)
    if "metadata" in rule:
        _validate_metadata(rule["metadata"], f"{path}.metadata", limits, errors)
    if value_check is not None and rule_type != "experiment":
        _field(rule, "value", path, errors, value_check)

    rollout: Decimal | None = None
    if rule_type in RANDOMIZED_RULE_TYPES:
        rollout = _validate_percentage(rule, "rollout_percentage", path, errors)
        _field(rule, "on_rollout_miss", path, errors, _one_of(ROLLOUT_MISS_POLICIES))
        _field(rule, "assignment_algorithm", path, errors, _one_of((ASSIGNMENT_ALGORITHM,)))
        _field(rule, "seed", path, errors, _SEED_CHECK)
        _field(rule, "assign_by", path, errors, _one_of((PERSON_ASSIGNMENT,)), False)
    variants: tuple[ValidatedVariant, ...] = ()
    holdout: ValidatedHoldout | None = None
    if rule_type == "experiment":
        _field(rule, "paused", path, errors, _VALUE_CHECKS["boolean"])
        variants = _validate_variants(rule, path, value_check, errors)
        if "holdout" in rule:
            holdout = _validate_holdout(rule["holdout"], f"{path}.holdout", errors)

    if len(errors) > before or predicates is None or value_check is None:
        return None
    return ValidatedRule(
        id=rule["id"],
        rule_type=rule_type,
        predicates=predicates,
        value=None if rule_type == "experiment" else canonical_value(rule["value"]),
        rollout_percentage=rollout,
        on_rollout_miss=rule["on_rollout_miss"] if rollout is not None else None,
        seed=rule["seed"] if rollout is not None else None,
        paused=experiment_rule_paused(rule),
        variants=variants,
        holdout=holdout,
    )


_ROLLOUT_ONLY = "Only percentage_rollout and experiment rules have this field."
_UNKNOWN_RULE_FIELD_DETAILS: dict[tuple[str, str], str] = {
    **{("targeted_release", name): _ROLLOUT_ONLY for name in _ROLLOUT_RULE_FIELDS},
    ("experiment", "value"): "Experiment rules return the values of their variants.",
}
_SEED_CHECK: "_Check" = (
    lambda v: isinstance(v, str) and 1 <= len(v) <= MAX_SEED_LENGTH,
    f"Must be between 1 and {MAX_SEED_LENGTH} characters.",
)
_ARRAY_CHECK: "_Check" = (lambda v: isinstance(v, list), "Must be an array.")
_VARIANT_KEY_CHECK: "_Check" = (
    lambda v: isinstance(v, str) and bool(_VARIANT_KEY.fullmatch(v)),
    "Must be letters, digits, hyphens or underscores.",
)


def _validate_variants(
    rule: Mapping[str, Any], path: str, value_check: "_Check | None", errors: list[ConfigError]
) -> tuple[ValidatedVariant, ...]:
    if not _field(rule, "variants", path, errors, _ARRAY_CHECK):
        return ()
    items, path = rule["variants"], f"{path}.variants"
    if len(items) > MAX_VARIANTS:
        errors.append(
            ConfigError(code="limit_exceeded", detail=f"At most {MAX_VARIANTS} variants are allowed.", attr=path)
        )
        return ()
    if len(items) < MIN_VARIANTS:
        errors.append(ConfigError(code="invalid", detail=f"At least {MIN_VARIANTS} variants are required.", attr=path))
        return ()
    variants: list[ValidatedVariant] = []
    seen_keys: set[str] = set()
    for index, variant in enumerate(items):
        validated = _validate_variant(variant, f"{path}[{index}]", value_check, seen_keys, errors)
        if validated is not None:
            variants.append(validated)
    # Sum only a fully validated list: without a valid return type no variant validates.
    if len(variants) == len(items) and sum(variant.weight for variant in variants) != 100:
        errors.append(ConfigError(code="invalid", detail="Variant weights must total exactly 100.", attr=path))
    return tuple(variants)


def _validate_variant(
    variant: object, path: str, value_check: "_Check | None", seen_keys: set[str], errors: list[ConfigError]
) -> ValidatedVariant | None:
    if not isinstance(variant, Mapping):
        errors.append(ConfigError(code="invalid", detail="Must be an object.", attr=path))
        return None
    before = len(errors)
    for name in variant:
        if name not in _VARIANT_FIELDS:
            errors.append(_unknown_field(f"{path}.{name}"))
    if _field(variant, "key", path, errors, _VARIANT_KEY_CHECK):
        if variant["key"] in seen_keys:
            errors.append(ConfigError(code="not_unique", detail="Variant keys must be unique.", attr=f"{path}.key"))
        seen_keys.add(variant["key"])
    weight = _validate_percentage(variant, "weight", path, errors)
    if value_check is not None:
        _field(variant, "value", path, errors, value_check)
    if len(errors) > before or weight is None or value_check is None:
        return None
    return ValidatedVariant(key=variant["key"], weight=weight, value=canonical_value(variant["value"]))


def _validate_holdout(holdout: object, path: str, errors: list[ConfigError]) -> ValidatedHoldout | None:
    if not isinstance(holdout, Mapping):
        errors.append(ConfigError(code="invalid", detail="Must be an object.", attr=path))
        return None
    before = len(errors)
    for name in holdout:
        if name not in _HOLDOUT_FIELDS:
            errors.append(_unknown_field(f"{path}.{name}"))
    _field(holdout, "seed", path, errors, _SEED_CHECK)
    exclusion = _validate_percentage(holdout, "exclusion_percentage", path, errors)
    if len(errors) > before or exclusion is None:
        return None
    return ValidatedHoldout(exclusion_percentage=exclusion, seed=holdout["seed"])


def _validate_targeting(rule: Mapping[str, Any], path: str, errors: list[ConfigError]) -> frozenset[Predicate] | None:
    if not _field(rule, "targeting", path, errors, (lambda v: isinstance(v, Mapping), "Must be an object.")):
        return None
    targeting = rule["targeting"]
    path = f"{path}.targeting"
    for name in targeting:
        if name != "properties":
            errors.append(_unknown_field(f"{path}.{name}"))
    if not _field(targeting, "properties", path, errors, _ARRAY_CHECK):
        return None
    properties = targeting["properties"]
    if len(properties) > MAX_PREDICATES_PER_RULE:
        errors.append(
            ConfigError(
                code="limit_exceeded",
                detail=f"At most {MAX_PREDICATES_PER_RULE} properties are allowed per rule.",
                attr=f"{path}.properties",
            )
        )
        return None
    predicates = [
        _validate_property(prop, f"{path}.properties[{index}]", errors) for index, prop in enumerate(properties)
    ]
    if any(predicate is None for predicate in predicates):
        return None
    return frozenset(predicate for predicate in predicates if predicate is not None)


def _validate_property(prop: object, path: str, errors: list[ConfigError]) -> Predicate | None:
    if not isinstance(prop, Mapping):
        errors.append(ConfigError(code="invalid", detail="Must be an object.", attr=path))
        return None
    before = len(errors)
    for name in prop:
        if name not in _PROPERTY_FIELDS:
            errors.append(_unknown_field(f"{path}.{name}"))
    _field(prop, "key", path, errors, (lambda v: isinstance(v, str) and bool(v), "Must be a non-empty string."))
    if not _field(prop, "type", path, errors, _one_of(PROPERTY_TYPES)):
        return None
    if prop["type"] != PropertyFilterType.PERSON:
        # Cohort and flag references need the dependency checks of the later dependency
        # validation task, and group properties need group assignment; none is admitted.
        # The checks below are person-property checks, so they must not run on these.
        errors.append(
            ConfigError(
                code="unsupported",
                detail=f"Targeting by {prop['type']} is not available yet. Only person properties are available.",
                attr=f"{path}.type",
            )
        )
        return None

    # The contract reads an omitted or null operator as ``exact``; its value is still checked.
    operator = prop.get("operator")
    if operator is None:
        operator = "exact"
    if not isinstance(operator, str) or operator not in PROPERTY_OPERATORS:
        errors.append(ConfigError(code="invalid", detail="Unknown operator.", attr=f"{path}.operator"))
    elif operator in _NON_PERSON_OPERATORS:
        errors.append(
            ConfigError(
                code="invalid", detail="Only cohort or flag properties use this operator.", attr=f"{path}.operator"
            )
        )
    else:
        value = prop.get("value")
        value_error = _property_value_error(operator, value)
        if value_error is not None:
            errors.append(ConfigError(code="invalid", detail=value_error, attr=f"{path}.value"))
        else:
            errors.extend(_list_item_errors(operator, value, f"{path}.value"))

    no_group_index = (lambda v: v is None, "Only group properties have a group type index.")
    _field(prop, "group_type_index", path, errors, no_group_index, False)
    _field(prop, "negation", path, errors, (_is_bool_or_none, "Must be true, false or null."), False)
    for name in ("cohort_name", "label"):
        _field(
            prop, name, path, errors, (lambda v: v is None or isinstance(v, str), "Must be a string or null."), False
        )
    names_ok = (
        lambda v: v is None or (isinstance(v, Mapping) and all(isinstance(name, str) for name in v.values())),
        "Must be an object of strings or null.",
    )
    _field(prop, "group_key_names", path, errors, names_ok, False)

    if len(errors) > before:
        return None
    return Predicate(
        key=prop["key"],
        operator=operator,
        value=json.dumps(prop.get("value"), sort_keys=True, separators=(",", ":")),
        negation=bool(prop.get("negation")),
    )


def _property_value_error(operator: str, value: Any) -> str | None:
    if _encoded_size(value, allow_nan=False) is None:
        return "Must be a finite number."
    if operator in _TEXT_COMPARISON_OPERATORS and _is_number(value):
        return _TEXT_NUMBER_DETAIL
    if operator in _EXACT_OPERATORS and not (isinstance(value, str | bool) or (isinstance(value, list) and value)):
        return "Must be a string, a boolean or a non-empty array of them."
    if operator in _DATE_OPERATORS and not (
        isinstance(value, str) and determine_parsed_date_for_property_matching(value) is not None
    ):
        return "Must be a date."
    if operator in _STRING_VALUE_OPERATORS and not isinstance(value, str):
        return "Must be a string."
    if operator in _NUMERIC_COMPARISON_OPERATORS and not (_is_number(value) or _is_numeric_string(value)):
        return _NUMERIC_DETAIL
    if operator in _LIST_VALUE_OPERATORS and not isinstance(value, list):
        return "Must be an array."
    if operator in SEMVER_OPERATORS and not (
        isinstance(value, str) and _is_semver(value.rstrip(".*") if operator == "semver_wildcard" else value)
    ):
        return "Must be a semver string."
    return None


def _list_item_errors(operator: str, value: Any, path: str) -> list[ConfigError]:
    if operator not in _EXACT_OPERATORS | _LIST_VALUE_OPERATORS or not isinstance(value, list):
        return []
    exact = operator in _EXACT_OPERATORS
    detail = "Must be a string or a boolean." if exact else "Must be a string."
    return [
        ConfigError(code="invalid", detail=_TEXT_NUMBER_DETAIL if _is_number(item) else detail, attr=f"{path}[{index}]")
        for index, item in enumerate(value)
        if not (isinstance(item, str) or (exact and isinstance(item, bool)))
    ]


def _is_semver(value: str) -> bool:
    """The flags service's check: numeric major, minor and patch, and a version its semver
    parser reads once missing components are padded and leading zeros stripped. ``parse_semver``
    alone also admits values that parser rejects, such as ``1.2.3.4`` and ``1.2.3-``.
    """
    try:
        parse_semver(value)
    except (ValueError, IndexError):
        return False
    version = value.strip()
    core_end = next((index for index, char in enumerate(version) if char in "-+"), len(version))
    core = version[:core_end].split(".")
    parts = [(part.lstrip("0") or "0") if part.isascii() and part.isdigit() else part for part in core]
    match = _STRICT_SEMVER.fullmatch(".".join(parts + ["0"] * (3 - len(parts))) + version[core_end:])
    return match is not None and all(int(number) <= _MAX_SEMVER_NUMBER for number in match.groups())


def _validate_metadata(metadata: object, path: str, limits: ValidationLimits, errors: list[ConfigError]) -> None:
    if not isinstance(metadata, Mapping):
        errors.append(ConfigError(code="invalid", detail="Must be an object.", attr=path))
        return
    size = _encoded_size(metadata, allow_nan=False)
    if size is None:
        errors.append(ConfigError(code="invalid", detail="Must be a JSON object.", attr=path))
    elif size > limits.max_metadata_bytes:
        errors.append(ConfigError(code="limit_exceeded", detail="The rule metadata is too large.", attr=path))


def _validate_percentage(obj: Mapping[str, Any], name: str, path: str, errors: list[ConfigError]) -> Decimal | None:
    if not _field(obj, name, path, errors, (_is_number, "Must be a finite number.")):
        return None
    value = obj[name]
    path = f"{path}.{name}"
    if not 0 <= value <= 100:
        errors.append(ConfigError(code="invalid", detail="Must be between 0 and 100.", attr=path))
        return None
    # ``str`` gives the shortest decimal that round-trips the float, so 33.33 has two
    # places while a binary-float remainder test would call it inexact. Nothing is rounded.
    decimal_value = Decimal(str(value))
    exponent = decimal_value.normalize().as_tuple().exponent
    assert isinstance(exponent, int)  # finite values never carry the NaN/infinity markers
    if -exponent > MAX_PERCENTAGE_DECIMALS:
        errors.append(
            ConfigError(
                code="invalid", detail=f"Must have at most {MAX_PERCENTAGE_DECIMALS} decimal places.", attr=path
            )
        )
        return None
    return decimal_value


_Check = tuple[Callable[[Any], bool], str]  # (accepts the value?, detail when it does not)


def _field(
    obj: Mapping[str, Any], name: str, path: str, errors: list[ConfigError], check: _Check, required: bool = True
) -> bool:
    """Record ``required``/``invalid`` for ``obj[name]``; True when the field is present and passes the check."""
    if name not in obj:
        if required:
            errors.append(_required(f"{path}.{name}"))
        return False
    ok, detail = check
    if not ok(obj[name]):
        errors.append(ConfigError(code="invalid", detail=detail, attr=f"{path}.{name}"))
        return False
    return True


def _one_of(allowed: tuple[str, ...]) -> _Check:
    detail = f"Must be {', '.join(allowed[:-1])} or {allowed[-1]}." if len(allowed) > 1 else f"Must be {allowed[0]}."
    return (lambda v: v in allowed, detail)


def _required(attr: str) -> ConfigError:
    return ConfigError(code="required", detail="This field is required.", attr=attr)


def _unknown_field(attr: str, detail: str | None = None) -> ConfigError:
    return ConfigError(code="unknown_field", detail=detail or "Unknown field.", attr=attr)


def _is_safe_number(value: object) -> bool:
    return _is_number(value) and -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER


def _is_object_value(value: object) -> bool:
    return isinstance(value, Mapping) and _is_nested_value(value, depth=1)


def _is_nested_value(value: object, *, depth: int) -> bool:
    """Depth counts object and array containers, with the returned object at level 1."""
    if isinstance(value, Mapping | list):
        items = value.values() if isinstance(value, Mapping) else value
        return depth <= MAX_OBJECT_DEPTH and all(_is_nested_value(item, depth=depth + 1) for item in items)
    return value is None or isinstance(value, bool | str) or _is_safe_number(value)


_VALUE_CHECKS: dict[str, _Check] = {
    "boolean": (lambda v: isinstance(v, bool), "Must be true or false."),
    "string": (lambda v: isinstance(v, str) and v != "", "Must be a non-empty string."),
    "number": (_is_safe_number, f"Must be a number from -{MAX_SAFE_INTEGER} to {MAX_SAFE_INTEGER}."),
    "object": (
        _is_object_value,
        f"Must be an object at most {MAX_OBJECT_DEPTH} levels deep with numbers from -{MAX_SAFE_INTEGER} to {MAX_SAFE_INTEGER}.",
    ),
}


def _is_bool_or_none(value: object) -> bool:
    return value is None or isinstance(value, bool)


def _is_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def _is_number(value: object) -> TypeGuard[int | float]:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return -sys.float_info.max <= value <= sys.float_info.max


def _is_numeric_string(value: object) -> bool:
    return isinstance(value, str) and _NUMERIC_STRING.fullmatch(value) is not None and math.isfinite(float(value))


def _has_finite_numbers(value: object) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int | float):
        return _is_number(value)
    if isinstance(value, Mapping):
        return all(_has_finite_numbers(item) for item in value.values())
    if isinstance(value, list | tuple):
        return all(_has_finite_numbers(item) for item in value)
    return True


def _encoded_size(value: object, *, allow_nan: bool = True) -> int | None:
    """Encoded byte size with the same encoding as the v1 filter-size check, or None when the value is not JSON.

    With ``allow_nan=False``, numbers must fit the finite binary64 range used by the flag service.
    """
    try:
        encoded = json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=allow_nan)
        if not allow_nan and not _has_finite_numbers(value):
            return None
        return len(encoded.encode("utf-8"))
    # Nesting past the recursion limit in the walk above is one more shape we cannot size.
    except (TypeError, ValueError, RecursionError):
        return None
