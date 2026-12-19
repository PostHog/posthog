from collections.abc import Mapping

from posthog.dataclasses import frozen

from products.feature_flags.backend.facade.config import detect_config_format
from products.feature_flags.backend.facade.edits import group_type_index, parse_percentage
from products.feature_flags.backend.facade.filters import condition_aggregation, condition_rollout_percentage
from products.feature_flags.backend.models.feature_flag import FeatureFlag


@frozen
class ConditionShape:
    rollout: float | None
    has_properties: bool
    aggregation: int | None


@frozen
class FlagDescription:
    """Every field goes to analytics as is.

    No field may hold a value a customer typed, such as a flag key or a variant key.
    """

    active: bool
    holdout: bool
    enrollment: bool
    multivariate: bool
    early_exit: bool
    evaluation_runtime: str | None
    conditions: tuple[ConditionShape, ...]
    variants: tuple[float | None, ...]


def _mappings(value: object) -> list[Mapping]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def describe_flag(flag: FeatureFlag) -> FlagDescription | None:
    if detect_config_format(flag.filters).kind != "v1":
        return None
    variants, runtime = _mappings(flag.variants), flag.evaluation_runtime
    conditions = tuple(
        ConditionShape(
            rollout=parse_percentage(condition_rollout_percentage(condition)),
            has_properties=bool(condition.get("properties")),
            aggregation=group_type_index(condition_aggregation(condition, flag.aggregation_group_type_index)),
        )
        for condition in _mappings(flag.conditions)
    )
    return FlagDescription(
        active=bool(flag.active) and not flag.deleted and not flag.archived,
        holdout=bool(flag.holdout),
        enrollment=flag.has_feature_enrollment,
        multivariate=bool(variants),
        early_exit=flag.early_exit,
        evaluation_runtime=runtime if runtime in dict(flag.EVALUATION_RUNTIME_CHOICES) else None,
        conditions=conditions,
        variants=tuple(parse_percentage(variant.get("rollout_percentage")) for variant in variants),
    )
