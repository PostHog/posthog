from collections.abc import Mapping

from posthog.dataclasses import frozen

from products.feature_flags.backend.facade.config import detect_config_format
from products.feature_flags.backend.facade.edits import parse_percentage
from products.feature_flags.backend.facade.filters import (
    condition_aggregation,
    condition_rollout_percentage,
    pinned_variant,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag


@frozen
class ConditionShape:
    rollout: float | None
    has_properties: bool
    aggregation: int | None
    pin: int | None


@frozen
class FlagDescription:
    active: bool
    holdout: bool
    holdout_exclusion: float | None
    enrollment: bool
    multivariate: bool
    early_exit: bool
    remote_configuration: bool
    device_bucketing: bool
    evaluation_runtime: str | None
    conditions: tuple[ConditionShape, ...]
    variants: tuple[float | None, ...]


def _mappings(value: object) -> list[Mapping]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _group_index(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _position(key: str | None, keys: list[str]) -> int | None:
    return None if key is None else keys.index(key)


def describe_flag(flag: FeatureFlag) -> FlagDescription | None:
    if detect_config_format(flag.filters).kind != "v1":
        return None
    variants, runtime, holdout = _mappings(flag.variants), flag.evaluation_runtime, flag.holdout
    exclusion = holdout.get("exclusion_percentage") if isinstance(holdout, Mapping) else None
    keys = [key for variant in variants if isinstance(key := variant.get("key"), str)]
    conditions = tuple(
        ConditionShape(
            rollout=parse_percentage(condition_rollout_percentage(condition)),
            has_properties=bool(condition.get("properties")),
            aggregation=_group_index(condition_aggregation(condition, flag.aggregation_group_type_index)),
            pin=_position(pinned_variant(condition, keys), keys),
        )
        for condition in _mappings(flag.conditions)
    )
    return FlagDescription(
        active=bool(flag.active) and not flag.deleted and not flag.archived,
        holdout=bool(holdout),
        holdout_exclusion=parse_percentage(exclusion),
        enrollment=flag.has_feature_enrollment,
        multivariate=bool(variants),
        early_exit=flag.early_exit,
        remote_configuration=bool(flag.is_remote_configuration),
        device_bucketing=flag.bucketing_identifier == "device_id",
        evaluation_runtime=runtime if runtime in dict(flag.EVALUATION_RUNTIME_CHOICES) else None,
        conditions=conditions,
        variants=tuple(parse_percentage(variant.get("rollout_percentage")) for variant in variants),
    )
