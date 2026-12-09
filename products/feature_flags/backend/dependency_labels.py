from collections.abc import Mapping
from typing import Any

from pydantic import JsonValue

from products.feature_flags.backend.facade.config import detect_config_format
from products.feature_flags.backend.types import PropertyFilterType

TARGETING_CONDITION_KEYS = ("groups", "super_groups", "holdout_groups")


def without_flag_dependency_labels(filters: JsonValue) -> JsonValue:
    """``filters`` without the ``label`` of any flag dependency in its release conditions.

    A flag dependency's label holds the depended-on flag's key, and a reader denied that flag must not
    see it. Only the rule targeting of a v2 document and the condition property lists of any other
    document can hold a flag dependency. Every other field is customer data, so a mapping there keeps
    its ``label`` even when its ``type`` is ``"flag"``. A document of an unsupported version is returned
    unchanged, because no field of it has a known meaning.
    """
    if not isinstance(filters, Mapping):
        return filters
    config_format = detect_config_format(filters).kind
    if config_format == "unsupported":
        return filters
    result: dict[str, Any] = dict(filters)
    if config_format == "v2":
        rules = filters.get("rules")
        if isinstance(rules, list):
            result["rules"] = [
                {**rule, "targeting": _condition_without_labels(rule["targeting"])}
                if isinstance(rule, Mapping) and "targeting" in rule
                else rule
                for rule in rules
            ]
        return result
    for key in TARGETING_CONDITION_KEYS:
        conditions = filters.get(key)
        if isinstance(conditions, list):
            result[key] = [_condition_without_labels(condition) for condition in conditions]
    return result


def _condition_without_labels(condition: Any) -> Any:
    if not isinstance(condition, Mapping) or not isinstance(condition.get("properties"), list):
        return condition
    return {
        **condition,
        "properties": [
            {key: value for key, value in prop.items() if key != "label"}
            if isinstance(prop, Mapping) and prop.get("type") == PropertyFilterType.FLAG
            else prop
            for prop in condition["properties"]
        ],
    }
