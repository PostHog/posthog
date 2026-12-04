"""Why a flag can't replicate to other projects.

Each blocker is an object or an ID that belongs to one project, so a copy in another project would point at the
wrong thing, or at nothing.
"""

from collections.abc import Iterator, Mapping
from typing import Any

from django.db import router

from products.experiments.backend.facade.feature_flags import flag_ids_with_live_experiment
from products.feature_flags.backend.facade.config import detect_config_format
from products.feature_flags.backend.models.feature_flag import FeatureFlag

COHORT_BLOCKER = "Flags that use cohorts can't replicate yet."
FLAG_DEPENDENCY_BLOCKER = "Flags that depend on other flags can't replicate yet."
GROUP_BLOCKER = "Flags that target groups can't replicate yet."
HOLDOUT_BLOCKER = "Flags in a holdout can't replicate yet."
EARLY_ACCESS_BLOCKER = "Flags with an early access feature can't replicate yet."
EXPERIMENT_BLOCKER = "Flags that an experiment uses can't replicate yet."
CONFIG_VERSION_BLOCKER = "Flags in the new rules format can't replicate yet."


def _groups(filters: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    groups = filters.get("groups") or []
    return [group for group in groups if isinstance(group, Mapping)]


def _properties(filters: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    for group in _groups(filters):
        for prop in group.get("properties") or []:
            if isinstance(prop, Mapping):
                yield prop


def replication_blockers(filters: object, *, used_by_experiment: bool) -> list[str]:
    """The reasons a flag with these filters can't replicate, in a stable order. Empty when it can."""
    if not isinstance(filters, Mapping) or detect_config_format(filters).kind != "v1":
        return [CONFIG_VERSION_BLOCKER]

    property_types = {prop.get("type") for prop in _properties(filters)}
    groups = _groups(filters)
    blockers: list[str] = []
    if "cohort" in property_types or any(group.get("exposure_frozen_cohort") is not None for group in groups):
        blockers.append(COHORT_BLOCKER)
    if "flag" in property_types:
        blockers.append(FLAG_DEPENDENCY_BLOCKER)
    if (
        "group" in property_types
        or filters.get("aggregation_group_type_index") is not None
        or any(group.get("aggregation_group_type_index") is not None for group in groups)
    ):
        blockers.append(GROUP_BLOCKER)
    if filters.get("holdout") or filters.get("holdout_groups"):
        blockers.append(HOLDOUT_BLOCKER)
    if filters.get("feature_enrollment"):
        blockers.append(EARLY_ACCESS_BLOCKER)
    if used_by_experiment:
        blockers.append(EXPERIMENT_BLOCKER)
    return blockers


def flag_used_by_experiment(flag: FeatureFlag) -> bool:
    return flag.pk is not None and bool(flag_ids_with_live_experiment([flag.pk], using=router.db_for_read(FeatureFlag)))


def flag_replication_blockers(flag: FeatureFlag) -> list[str]:
    """``replication_blockers`` for a saved flag, with its experiments read from the database."""
    return replication_blockers(flag.filters, used_by_experiment=flag_used_by_experiment(flag))
