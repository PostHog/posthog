"""Experiment service — single source of truth for experiment business logic."""

import json
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from copy import copy, deepcopy
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, Literal, TypedDict, get_args
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import BooleanField, Case, CharField, F, Q, QuerySet, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce, Now, NullIf
from django.utils import timezone

import pydantic
import structlog
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.schema import (
    ActionsNode,
    ExperimentEventExposureConfig,
    ExperimentExposureCriteria,
    ExperimentWarehouseNativeExposureConfig,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings, LimitContext
from posthog.hogql.query import execute_hogql_query

from posthog.api.cohort import (
    ALLOW_HIDDEN_EVENT_CRITERIA_CONTEXT_KEY,
    CohortSerializer,
    get_flags_blocking_cohort_deletion,
)
from posthog.api.utils import ServiceRequest, parse_id_list
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.constants import (
    ACTIONS,
    DATA_WAREHOUSE_ENTITIES,
    EVENTS,
    TREND_FILTER_TYPE_ACTIONS,
    TREND_FILTER_TYPE_DATA_WAREHOUSE,
    TREND_FILTER_TYPE_EVENTS,
    AvailableFeature,
)
from posthog.dataclasses import frozen
from posthog.event_usage import EventSource, report_user_action
from posthog.exceptions import (
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, log_activity
from posthog.models.activity_logging.model_activity import is_impersonated_session
from posthog.models.activity_logging.utils import get_changed_fields_local
from posthog.models.integration.github import GITHUB_LOGIN_RE
from posthog.models.person.util import get_person_ids_and_uuids_by_uuids
from posthog.models.property.parse import parse_property_group_data
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import Team
from posthog.models.user import User

from products.approvals.backend.actions.experiments import LaunchExperimentAction
from products.approvals.backend.ownership import scope_by_owner_enabled
from products.approvals.backend.policies import PolicyEngine
from products.cohorts.backend.models.cohort import Cohort
from products.experiments.backend.cohort_references import cohort_ids
from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentVelocityStats,
    ExperimentVersionConflict,
)
from products.experiments.backend.facade.enums import FEATURE_FLAG_CONFIG_KEYS, LEGACY_METRIC_KINDS
from products.experiments.backend.facade.launch_signals import experiment_launched
from products.experiments.backend.flag_cleanup import build_cleanup_prompt, cleanup_plan
from products.experiments.backend.flag_ownership import assert_experiment_deletable, assert_experiment_restorable
from products.experiments.backend.health.context import load_health_context
from products.experiments.backend.health.registry import (
    EXPERIMENT_HEALTH_CHECKS,
    evaluate as evaluate_health,
)
from products.experiments.backend.hogql_queries import CONTROL_VARIANT_KEY, get_baseline_variant_key
from products.experiments.backend.hogql_queries.exposure_query_logic import (
    DEFAULT_EXPOSURE_EVENT,
    EXPERIMENT_EXPOSURE_EVENT,
    apply_exposure_criteria_defaults,
    build_exposure_event_conditions,
    exposure_event_names,
    get_exposure_event_and_property,
    resolve_default_exposure_event,
    rule_exposure_criteria_error,
)
from products.experiments.backend.logic.result_stats import MetricTimeseries
from products.experiments.backend.logic.timeseries_text import ExperimentTimeseriesFormatter
from products.experiments.backend.metric_calculation.config import (
    ExperimentCalculationSettings,
    build_primary_calculation_configs,
    get_metric_calculation_config,
    saved_metric_calculation_keys,
    settings_rule,
    stamp_calculation_keys,
)
from products.experiments.backend.metric_calculation.results import DailyTimeseries, MetricResultStore
from products.experiments.backend.metric_resolution import (
    MetricRole,
    apply_saved_metric_overrides,
    find_metric_dict,
    get_effective_experiment_metrics,
)
from products.experiments.backend.metric_utils import filter_metric_group_ids_by_event
from products.experiments.backend.metric_validation import (
    defined_event_names,
    extract_entity_nodes,
    parse_and_validate_metric,
    validate_metric_action_ids,
    validate_saved_metric_link_overrides,
)
from products.experiments.backend.models.experiment import (
    EXPOSURE_FROZEN_COHORT_KEY,
    EXPOSURE_FROZEN_GROUP_KEY,
    EXPOSURE_FROZEN_GROUP_MARKER,
    Experiment,
    ExperimentHoldout,
    ExperimentSavedMetric,
    ExperimentTimeseriesRecalculation,
    ExperimentToSavedMetric,
    ExposureFreezeBlocker,
    build_rule_snapshot,
    experiment_has_legacy_metrics,
    experiment_variants,
)
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.presentation.list_filters import parse_tag_names
from products.experiments.backend.result_serialization import strip_step_sessions
from products.experiments.backend.running_time_target import valid_minimum_detectable_effect
from products.experiments.backend.task_profiles import CLEANUP
from products.experiments.backend.warehouse_access_control import (
    changed_metric_definitions,
    enforce_exposure_compile,
    enforce_metrics_compile,
    metric_compiler_for,
    validate_warehouse_metrics,
)
from products.experiments.backend.warehouse_native_sources import (
    validate_experiment_warehouse_native_sources,
    warehouse_native_exposure_config,
)
from products.feature_flags.backend.api.feature_flag import parse_created_by_ids
from products.feature_flags.backend.facade.api import (
    archive_flag,
    create_flag,
    flag_disable_requires_approval,
    set_flag_active,
    ship_variant as ship_flag_variant,
    unarchive_flag,
    update_flag,
    user_can_create_flags,
    user_can_edit_flag,
    validate_flag_restorable,
)
from products.feature_flags.backend.facade.config import ConfigFormatError, detect_config_format
from products.feature_flags.backend.facade.filters import (
    restrict_groups_to_cohort,
    set_holdout,
    strip_group_cohort_restriction,
)
from products.feature_flags.backend.facade.rules import (
    ExperimentRuleConfig,
    ExperimentRuleError,
    experiment_rule_from_snapshot,
    experiment_rule_ids,
)
from products.feature_flags.backend.models.feature_flag import FeatureFlag, experiment_eligibility_error
from products.feature_flags.backend.ownership import FLAG_OWNER_EXPERIMENT, assert_flag_available_for
from products.notifications.backend.facade.api import (
    NotificationData,
    NotificationType,
    Priority,
    SourceType,
    TargetType,
    create_notification,
)
from products.tasks.backend.facade import api as tasks_facade

logger = structlog.get_logger(__name__)


class _SavedMetricLinkWriteSerializer(serializers.ModelSerializer):
    # Checks that both ids exist and that the metadata is not null, and answers a 400 when they fail.
    class Meta:
        model = ExperimentToSavedMetric
        fields = ["experiment", "saved_metric", "metadata"]


def _create_saved_metric_link(*, experiment_id: int, saved_metric_id: int, metadata: Any, context: dict) -> None:
    serializer = _SavedMetricLinkWriteSerializer(
        data={"experiment": experiment_id, "saved_metric": saved_metric_id, "metadata": metadata},
        context=context,
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()


CleanupRepositorySource = Literal["explicit", "team_default", "single_repo", "ambiguous", "no_integration"]


class CleanupRepositoryTarget(TypedDict):
    repository: str | None
    source: CleanupRepositorySource
    candidates: list[str]


class CleanupRequestSummary(TypedDict):
    """What _maybe_open_cleanup_pr decided, for the analytics on the end/ship path."""

    attempted: bool
    repository_source: CleanupRepositorySource | None
    skip_reason: Literal["no_conclusion", "no_repository", "flag_rule", "error"] | None
    confident: bool | None


DEFAULT_ROLLOUT_PERCENTAGE = 100

ExperimentCreationMode = Literal["new", "duplicate", "copy_to_project"]
# The launch action is not the only way to launch. A create call or an update that sets the start date launches too.
ExperimentLaunchPath = Literal["launch_endpoint", "create_request", "update_start_date"]

# A launch whose start_date is older than this is a backdated launch (e.g. a move from another tool).
BACKDATED_LAUNCH_THRESHOLD = timedelta(days=1)


def _is_imported_concluded(experiment: Experiment) -> bool:
    """An experiment whose end_date has passed at create or launch never ran in PostHog: it is an import."""
    return experiment.end_date is not None and experiment.end_date <= timezone.now()


DEFAULT_VARIANTS = [
    {"key": "control", "name": "Control Group", "rollout_percentage": 50},
    {"key": "test", "name": "Test Variant", "rollout_percentage": 50},
]

# Synchronous freeze-exposure bounds. The freeze builds the snapshot inline in the web request, so the
# request must finish before the ingress ends it at 120 seconds. After that the caller gets an error.
#
# The query timeout bounds the ClickHouse scan of the exposure events only. The user cap bounds the
# two steps that the timeout does NOT cover. Both are linear in the number of exposed users, and
# together they are almost all of the freeze duration:
# - the personhog lookup: one RPC per PERSONHOG_BATCH_SIZE users, FREEZE_EXPOSURE_RESOLVE_CONCURRENCY at a time
# - the cohort write: sequential batches of 1000, each with a ClickHouse read, a ClickHouse insert
#   and a personhog insert
#
# The cap is sized so that the slowest freeze stays below the ingress limit. As of October 2026 the
# slowest measured cost in production is about 0.5 ms per exposed user, which is about 105 seconds
# at the cap. Every freeze logs its user count and step durations as experiment_freeze_exposure_timing.
# Read those logs and repeat this calculation before you raise the cap.
#
# A longer build also widens the gap between the scan and the flag save. A user who is first exposed
# in that gap is not in the snapshot and loses their variant when the flag narrows.
#
# Flag evaluation does not depend on the cap. It does one indexed lookup per person, whatever the
# cohort size. An experiment over either bound is rejected. To freeze such an experiment, populate
# the cohort in a background task and narrow the flag only after the cohort is complete.
FREEZE_EXPOSURE_QUERY_TIMEOUT_SECONDS = 20
FREEZE_EXPOSURE_MAX_EXPOSED_USERS = 200_000
# Cohort membership is person-keyed, so exposed users without a person profile (anonymous
# "personless" traffic, or since-deleted persons) can never match the snapshot cohort and would
# silently lose their variant at freeze time. A small unresolvable share is tolerated as
# deletion/merge noise; beyond this share the freeze is rejected as unable to keep its promise.
FREEZE_EXPOSURE_MAX_UNRESOLVED_SHARE = 0.05
# Concurrent personhog batch lookups while resolving the exposed set. Deliberately modest: each
# in-flight RPC can occupy up to 2 connections of a replica's 5-connection bulk Postgres pool, so
# higher values mostly move the queue server-side. Sized like the other request-path fan-outs
# (e.g. RUN_WIDGETS_QUERY_CONCURRENCY); 1 falls back to fully sequential resolution.
FREEZE_EXPOSURE_RESOLVE_CONCURRENCY = 4
# Shared by snapshot creation and cleanup: cleanup only touches cohorts carrying this prefix, so a
# cohort id stamped into the (user-editable) flag filters can't point it at an arbitrary cohort.
FREEZE_EXPOSURE_SNAPSHOT_NAME_PREFIX = "Exposure snapshot for experiment "

# Auto-saved sample-size estimate, not a user edit: skip the "experiment updated" event.
RUNNING_TIME_ONLY_CHANGED_FIELDS = ["running_time_calculation"]

# The update fields that can change which data sources an experiment reads.
_WAREHOUSE_NATIVE_SOURCE_FIELDS = frozenset({"exposure_criteria", "metrics", "metrics_secondary", "saved_metrics_ids"})

_INLINE_METRIC_FIELD_ROLES: tuple[tuple[str, MetricRole], ...] = (
    ("metrics", "primary"),
    ("metrics_secondary", "secondary"),
)

# Deprecated flag-config sub-keys under `parameters` that should move to the `feature_flag` object.
# Kept in sync with the model's `parameters` deprecation comment. Used to attribute deprecated-field
# usage to organizations for migration outreach.
_DEPRECATED_PARAMETERS_KEYS = frozenset(
    {
        "feature_flag_variants",
        "rollout_percentage",
        "aggregation_group_type_index",
        "feature_flag_payloads",
        "ensure_experience_continuity",
    }
)


def _deprecated_parameters_keys_in_request(request: Any) -> list[str]:
    """The deprecated flag-config keys still sent through the raw request body's `parameters` dict, sorted.

    Reads the raw request body, not validated_data: ExperimentSerializer folds/strips deprecated
    `parameters` input before validation, so only the raw body reveals whether a client still writes
    flag config through the old dialect. Raw presence deliberately includes faithful projection echoes,
    since an echoed key is a key the client read back from the projection.
    """
    try:
        body = request.data
    except Exception:
        return []
    if not isinstance(body, dict):
        return []
    params = body.get("parameters")
    if not isinstance(params, dict):
        return []
    return sorted(set(params) & _DEPRECATED_PARAMETERS_KEYS)


def _deprecated_fields_in_request(request: Any) -> dict[str, Any]:
    """Which deprecated create-API fields the client sent, as `experiment created` event props.

    Reads the raw request body, not validated_data: ExperimentSerializer._normalize_feature_flag_input
    folds the new `feature_flag` object into `parameters` before validation, so only the raw body
    distinguishes deprecated `parameters` usage from new-API usage.
    """
    try:
        body = request.data
    except Exception:
        return {}
    if not isinstance(body, dict):
        return {}

    sent: list[str] = []
    params = body.get("parameters")
    if isinstance(params, dict) and params:
        sent.append("parameters")
    if body.get("secondary_metrics"):
        sent.append("secondary_metrics")
    if body.get("filters"):
        sent.append("filters")

    props: dict[str, Any] = {"experiment_create_deprecated_fields": sent}
    deprecated_param_keys = _deprecated_parameters_keys_in_request(request)
    if deprecated_param_keys:
        props["experiment_create_deprecated_parameters_keys"] = deprecated_param_keys
    return props


# The user-facing validation message for each freeze-exposure blocker the model can report.
_FREEZE_EXPOSURE_BLOCKER_MESSAGES: dict[ExposureFreezeBlocker, str] = {
    "draft": "Experiment has not been launched yet.",
    "stopped": "Experiment has already ended.",
    "paused": "Cannot freeze a paused experiment. Resume it first.",
    "already_frozen": "Experiment exposure is already frozen.",
    "no_flag": "Experiment does not have a feature flag linked.",
    "flag_deleted": "Experiment's feature flag has been deleted.",
    "flag_rule": "Experiments on a feature flag rule cannot have their exposure frozen yet.",
    "group_aggregation": "Group-aggregated experiments cannot have their exposure frozen.",
    "holdout": (
        "Experiments in a holdout cannot have their exposure frozen: holdout assignment is "
        "evaluated before release conditions, so new users would keep entering the holdout."
    ),
    "super_groups": (
        "This experiment's feature flag has early access conditions, which are evaluated "
        "before release conditions, so freezing cannot stop new enrollment."
    ),
    "no_groups": "Experiment's feature flag has no release conditions to freeze.",
}

# Dict literals keyed by a Literal union aren't exhaustiveness-checked, and the union's
# variants span two modules — fail at import rather than 500 on a missing message.
_expected_blockers = {variant for literal in get_args(ExposureFreezeBlocker) for variant in get_args(literal)}
assert set(_FREEZE_EXPOSURE_BLOCKER_MESSAGES) == _expected_blockers, (
    f"_FREEZE_EXPOSURE_BLOCKER_MESSAGES out of sync with ExposureFreezeBlocker: "
    f"{_expected_blockers ^ set(_FREEZE_EXPOSURE_BLOCKER_MESSAGES)}"
)


def _restrict_filters_to_frozen_cohort(filters: dict, cohort_id: int) -> dict:
    """The facade's generic cohort restriction, bound to the experiments freeze marker."""
    return restrict_groups_to_cohort(
        filters,
        cohort_id,
        marker_key=EXPOSURE_FROZEN_GROUP_KEY,
        cohort_key=EXPOSURE_FROZEN_COHORT_KEY,
        marker_note=EXPOSURE_FROZEN_GROUP_MARKER,
    )


def _strip_frozen_exposure(filters: dict) -> tuple[dict, list[int]]:
    """Inverse of _restrict_filters_to_frozen_cohort: strip the freeze marker and its cohort
    conditions, returning the stripped filters plus the snapshot cohort ids for cleanup."""
    return strip_group_cohort_restriction(
        filters,
        marker_key=EXPOSURE_FROZEN_GROUP_KEY,
        cohort_key=EXPOSURE_FROZEN_COHORT_KEY,
        marker_note=EXPOSURE_FROZEN_GROUP_MARKER,
    )


def _apply_holdout(filters: dict, holdout: ExperimentHoldout | None) -> dict:
    """The facade's plain-value holdout setter, bound to the experiments holdout model."""
    return set_holdout(
        filters,
        holdout_id=holdout.id if holdout else None,
        exclusion_percentage=holdout.exclusion_percentage if holdout else None,
    )


def _first_legacy_filter_entity(filter_data: dict) -> dict[str, Any] | None:
    """Returns the first action, event or data warehouse entry of a legacy insight filter, with its `type` set."""
    entities: list[dict[str, Any]] = []
    for key, entity_type in (
        (ACTIONS, TREND_FILTER_TYPE_ACTIONS),
        (EVENTS, TREND_FILTER_TYPE_EVENTS),
        (DATA_WAREHOUSE_ENTITIES, TREND_FILTER_TYPE_DATA_WAREHOUSE),
    ):
        raw = filter_data.get(key)
        if not raw:
            continue
        if isinstance(raw, str):
            raw = json.loads(raw)
        entities.extend({**entity, "type": entity_type} for entity in raw)
    # An entry with order 0 or no order sorts first, the same as legacy insight filter parsing.
    return min(
        entities,
        key=lambda entity: (int(entity["order"]) if entity.get("order") is not None else 0) or -1,
        default=None,
    )


def _tracked_health_finding(finding: ExperimentHealthFinding) -> str:
    # pinned: `code:subcode:severity:reason`, as on the page's `experiment health checked`. Insights split each
    # string on `:`, so every field is present, empty when the finding has none.
    return ":".join([finding.code.value, finding.subcode or "", finding.severity.value, finding.reason or ""])


# Fields a stale write may still change. The metric collections merge per uuid — each metric
# carries a stable server-assigned uuid, so concurrent intent is preserved — and the ordering
# arrays are a display hint, so the client's array is taken as sent. A stale write touching anything else conflicts
# outright: scalar fields have no sub-identity to merge on, and the edit was likely written
# against context that has since changed (e.g. a description phrased for metrics someone
# edited meanwhile).
CONCURRENCY_MERGEABLE_FIELDS = frozenset(
    {
        "metrics",
        "metrics_secondary",
        "saved_metrics_ids",
        "primary_metrics_ordered_uuids",
        "secondary_metrics_ordered_uuids",
    }
)


def _metric_merge_view(metric: dict) -> dict:
    """A metric dict as compared for concurrency resolution: server-derived keys stripped.

    `fingerprint` is recomputed from experiment-level fields on every write (launch, stats
    changes), so including it would make server-side churn look like a concurrent edit.
    """
    return {k: v for k, v in metric.items() if k != "fingerprint"}


def _metric_list_view(metrics: list | None) -> list:
    """A whole metric array as compared for concurrency resolution: per-item merge views,
    order-sensitive."""
    return [_metric_merge_view(m) if isinstance(m, dict) else m for m in (metrics or [])]


def _metrics_by_uuid(metrics: list | None) -> dict[str, dict]:
    return {m["uuid"]: m for m in (metrics or []) if isinstance(m, dict) and m.get("uuid")}


def _merge_metric_arrays(base: list | None, theirs: list | None, mine: list | None) -> tuple[list[dict], list[str]]:
    """Three-way merge of a metric array, keyed by metric uuid.

    ``base`` is the client's last-seen state, ``theirs`` the current stored state, ``mine``
    the submitted array. Per uuid: whichever side changed it wins; both sides changing it
    differently (including edit-vs-delete) is a conflict. Returns (merged, conflicting_uuids).
    """
    base_by = _metrics_by_uuid(base)
    theirs_by = _metrics_by_uuid(theirs)
    mine_by = _metrics_by_uuid(mine)
    # Metrics submitted without a uuid are new additions (uuids are server-assigned on write).
    additions_without_uuid = [m for m in (mine or []) if not (isinstance(m, dict) and m.get("uuid"))]

    def changed(a: dict | None, b: dict | None) -> bool:
        if (a is None) != (b is None):
            return True
        return a is not None and b is not None and _metric_merge_view(a) != _metric_merge_view(b)

    merged: list[dict] = []
    conflicts: list[str] = []
    for uuid in [*theirs_by, *(u for u in mine_by if u not in theirs_by)]:
        base_metric, their_metric, my_metric = base_by.get(uuid), theirs_by.get(uuid), mine_by.get(uuid)
        if not changed(their_metric, base_metric):
            survivor = my_metric
        elif not changed(my_metric, base_metric):
            survivor = their_metric
        elif not changed(my_metric, their_metric):
            survivor = my_metric
        else:
            conflicts.append(uuid)
            continue
        if survivor is not None:
            merged.append(survivor)
    merged.extend(additions_without_uuid)
    return merged, conflicts


def _links_by_id(links: list | None) -> dict[int, dict]:
    return {
        link["id"]: (link.get("metadata") or {})
        for link in (links or [])
        if isinstance(link, dict) and link.get("id") is not None
    }


def _merge_saved_metric_links(
    base: list | None, theirs: list | None, mine: list | None
) -> tuple[list[dict], list[str]]:
    """Three-way merge of saved-metric link lists (``[{id, metadata}]``), keyed by saved-metric id."""
    _MISSING = object()
    base_by = _links_by_id(base)
    theirs_by = _links_by_id(theirs)
    mine_by = _links_by_id(mine)

    merged: list[dict] = []
    conflicts: list[str] = []
    for link_id in [*theirs_by, *(i for i in mine_by if i not in theirs_by)]:
        base_link = base_by.get(link_id, _MISSING)
        their_link = theirs_by.get(link_id, _MISSING)
        my_link = mine_by.get(link_id, _MISSING)
        if their_link == base_link:
            survivor = my_link
        elif my_link == base_link:
            survivor = their_link
        elif my_link == their_link:
            survivor = my_link
        else:
            conflicts.append(f"saved_metric:{link_id}")
            continue
        if survivor is not _MISSING:
            merged.append({"id": link_id, "metadata": survivor})
    return merged, conflicts


# The client base uses API field names while validated payloads use model field names.
_SCALAR_BASE_ALIASES = {"holdout": "holdout_id"}

_SCALAR_MISSING = object()


# Canonicalization depth bound: values needing conversion (datetimes, model instances) only
# occur in the shallow, schema-shaped parts of a payload, while the unrestricted JSON fields
# can nest arbitrarily deep — beyond this depth values are JSON-native on all three sides,
# so plain equality compares them correctly without recursing down the interpreter stack.
_CONCURRENCY_VIEW_MAX_DEPTH = 32


def _concurrency_value_view(value: Any, depth: int = 0) -> Any:
    """A scalar value as compared for concurrency resolution, canonicalized so the three
    representations of one field agree: the client's base echoes API JSON (ISO datetime
    strings, related-object ids), the payload carries validated Python objects (datetimes,
    model instances), and the row holds ORM values."""
    if isinstance(value, datetime):
        # Match DRF's rendering, which the client echoes back: isoformat with +00:00 as Z.
        iso = value.isoformat()
        return iso[:-6] + "Z" if iso.endswith("+00:00") else iso
    if isinstance(value, UUID):
        return str(value)
    pk = getattr(value, "pk", None)
    if pk is not None:
        return pk
    if depth >= _CONCURRENCY_VIEW_MAX_DEPTH:
        return value
    if isinstance(value, dict):
        return {key: _concurrency_value_view(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_concurrency_value_view(item, depth + 1) for item in value]
    return value


# Estimate keys the running-time calculator auto-saves on every results load of a launched
# experiment, silently bumping the version. Comparing them would make that machine churn read
# as a concurrent user edit and 409 any stale tab's save that carries the field, so concurrency
# resolution only compares the user-set configuration around them (mirroring how metric
# ``fingerprint`` churn is stripped by ``_metric_merge_view``).
_RUNNING_TIME_MACHINE_KEYS = frozenset({"recommended_running_time", "recommended_sample_size"})


def _scalar_merge_view(field: str, value: Any) -> Any:
    """The value of one scalar payload field as compared for concurrency resolution.

    ``parameters`` needs shape normalization on top of value canonicalization: reads project
    the linked flag's config into it (``projected_parameters`` in ``logic/experiments.py``)
    while writes strip that config before storage, so a client-echoed base only matches the
    stored column when all sides are compared flag-stripped, with empty and null collapsed.
    ``running_time_calculation`` is compared with its machine-recomputed estimate keys
    stripped for the same reason (see ``_RUNNING_TIME_MACHINE_KEYS``).
    """
    if field == "parameters":
        if value is None:
            return {}
        if isinstance(value, dict):
            value = ExperimentService.strip_feature_flag_config(value)
    if field == "running_time_calculation":
        if value is None:
            return {}
        if isinstance(value, dict):
            value = {key: item for key, item in value.items() if key not in _RUNNING_TIME_MACHINE_KEYS}
    return _concurrency_value_view(value)


def _resolve_scalar_updates(update_data: dict, original: Mapping, current_values: Mapping) -> list[str]:
    """Per-field three-way merge for the scalar (non-mergeable) fields of a stale write.

    Per field: an echo of the current value is a no-op; if only this write changed it, it
    applies; if only the other side changed it (the payload echoes the base), the field is
    dropped so the concurrent edit survives; both sides changing it differently is a
    conflict. Without a base value for the field, anything but an echo of the current value
    conflicts — the conservative behavior clients that only send metric bases keep. Mutates
    ``update_data`` in place (dropping other-side-owned fields) and returns the conflicting
    field names, sorted.
    """
    conflicts: list[str] = []
    scalar_fields = sorted(set(update_data) - CONCURRENCY_MERGEABLE_FIELDS - {"feature_flag_key"})
    for field in scalar_fields:
        mine = _scalar_merge_view(field, update_data[field])
        current = _scalar_merge_view(field, current_values.get(field, _SCALAR_MISSING))
        if mine == current:
            continue
        base = original.get(_SCALAR_BASE_ALIASES.get(field, field), _SCALAR_MISSING)
        if base is not _SCALAR_MISSING:
            base = _scalar_merge_view(field, base)
            if base == current:
                continue
            if mine == base:
                del update_data[field]
                continue
        conflicts.append(field)
    return conflicts


@frozen
class _EnsuredFlag:
    """The flag that a new experiment runs on, and the variants it uses."""

    feature_flag: FeatureFlag
    variants: list[dict]
    # The experiment rule that the experiment links when the flag has rules (config version 2).
    rule: ExperimentRuleConfig | None = None


class ExperimentQueryStatus(str, Enum):
    """
    Filter values for the experiment list endpoint.

    PAUSED and EXPOSURE_FROZEN are derived (not stored): an experiment is paused when its stored
    status is RUNNING and its linked feature flag is inactive; it is exposure-frozen when its flag
    release groups carry the freeze marker. RUNNING, PAUSED, and EXPOSURE_FROZEN are mutually
    exclusive at the API layer, mirroring the precedence of Experiment.status_label.
    """

    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    EXPOSURE_FROZEN = "exposure_frozen"
    STOPPED = "stopped"
    ALL = "all"


class ExperimentService:
    """Single source of truth for experiment business logic."""

    def __init__(self, team: Team, user: Any):
        self.team = team
        self.user = user

    @staticmethod
    def validate_experiment_date_range(start_date: datetime | None, end_date: datetime | None) -> None:
        """Validate experiment start/end date ordering."""
        if start_date and end_date and start_date >= end_date:
            raise ValidationError("End date must be after start date")

    @staticmethod
    def _validate_excluded_variant_keys(
        excluded_variants: list[str], variant_keys: Iterable[str], baseline_key: str
    ) -> None:
        """Semantic checks for excluded variants against an already-resolved variant set.

        Variant keys come from the linked feature flag (the source of truth), so the canonical
        `excluded_variants` path validates without re-sending `feature_flag_variants`.
        """
        if not excluded_variants:
            return

        variant_key_set = set(variant_keys)

        holdout_excluded = {k for k in excluded_variants if k.startswith("holdout-")}
        if holdout_excluded:
            raise ValidationError(f"cannot exclude holdout pseudo-variants: {sorted(holdout_excluded)}")

        if baseline_key in excluded_variants:
            raise ValidationError(f"baseline variant cannot be excluded ('{baseline_key}')")

        unknown = set(excluded_variants) - variant_key_set
        if unknown:
            raise ValidationError(f"unknown variants for this experiment: {sorted(unknown)}")

        if not variant_key_set - set(excluded_variants) - {baseline_key}:
            raise ValidationError("at least one test variant must remain in analysis")

    @staticmethod
    def validate_excluded_variants(value: list[str] | None) -> None:
        """Shape check for the canonical excluded_variants list (the serializer also enforces
        this via ListField, but direct service callers don't go through it).

        Semantic checks (holdout/baseline/unknown/at-least-one-remains) run in create/update
        against the resolved feature-flag variants — see ``_validate_excluded_variant_keys``.
        """
        if value is None:
            return
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValidationError("excluded_variants must be a list of strings")

    RUNNING_TIME_CALCULATION_KEYS = (
        "minimum_detectable_effect",
        "recommended_running_time",
        "recommended_sample_size",
        "exposure_estimate_config",
    )

    @staticmethod
    def validate_running_time_calculation(value: dict | None) -> None:
        """Validate the running-time calculator config accepted by the API layer."""
        if not value:
            return
        if not isinstance(value, dict):
            raise ValidationError("running_time_calculation must be an object")

        unknown = set(value.keys()) - set(ExperimentService.RUNNING_TIME_CALCULATION_KEYS)
        if unknown:
            raise ValidationError(f"running_time_calculation got unknown keys: {sorted(unknown)}")

        for key in ("minimum_detectable_effect", "recommended_running_time", "recommended_sample_size"):
            number = value.get(key)
            if number is not None and (isinstance(number, bool) or not isinstance(number, int | float)):
                raise ValidationError(f"{key} must be a number")

        exposure_estimate_config = value.get("exposure_estimate_config")
        if exposure_estimate_config is not None and not isinstance(exposure_estimate_config, dict):
            raise ValidationError("exposure_estimate_config must be an object")

    EXPOSURE_CONFIG_KINDS = ("ExperimentEventExposureConfig", "ActionsNode")

    EXPOSURE_CONFIG_HINT = (
        "Expected either an event-based config like "
        "{'kind': 'ExperimentEventExposureConfig', 'event': '<event_name>', 'properties': []} "
        "or an action-based config like {'kind': 'ActionsNode', 'id': <action_id>}."
    )

    # Cap user-supplied values reflected into validation error messages so a large
    # or sensitive payload cannot bloat responses, logs, or error tracking. repr()
    # already escapes control characters, so the only remaining concern is length.
    _ERROR_VALUE_MAX_LEN = 80

    @classmethod
    def _safe_repr(cls, value: object) -> str:
        rendered = repr(value)
        if len(rendered) > cls._ERROR_VALUE_MAX_LEN:
            return rendered[: cls._ERROR_VALUE_MAX_LEN] + "...(truncated)"
        return rendered

    @classmethod
    def validate_experiment_exposure_criteria(cls, exposure_criteria: object) -> None:
        """Validate experiment exposure criteria payloads.

        Accepts `object` because the input arrives from a DRF `JSONField`, which
        can deserialize to any JSON shape. The validator narrows defensively.
        """
        if exposure_criteria is None:
            return

        if not isinstance(exposure_criteria, dict):
            raise ValidationError(
                f"exposure_criteria must be an object, got {type(exposure_criteria).__name__}. "
                "Expected shape: {'filterTestAccounts': <bool>, 'exposure_config': <object>}."
            )

        # Reject unknown top-level keys: they used to be silently saved, and the strict
        # read-side parse then broke every results/exposure query for the experiment.
        unknown_keys = set(exposure_criteria) - set(ExperimentExposureCriteria.model_fields)
        if unknown_keys:
            hint = (
                " Property filters on the exposure event belong at exposure_criteria.exposure_config.properties."
                if "properties" in unknown_keys
                else ""
            )
            raise ValidationError(
                f"exposure_criteria contains unknown key(s): {', '.join(sorted(unknown_keys))}.{hint} "
                f"Allowed keys: {', '.join(sorted(ExperimentExposureCriteria.model_fields))}."
            )

        if "filterTestAccounts" in exposure_criteria:
            filter_test_accounts = exposure_criteria["filterTestAccounts"]
            if not isinstance(filter_test_accounts, bool):
                raise ValidationError(
                    f"exposure_criteria.filterTestAccounts must be a boolean, got "
                    f"{type(filter_test_accounts).__name__}: {cls._safe_repr(filter_test_accounts)}."
                )

        # Explicit null is how API clients clear a config (the generated types are
        # nullable), so only validate shape when a value is present.
        if exposure_criteria.get("exposure_config") is not None:
            cls._validate_exposure_config_shape(
                exposure_criteria["exposure_config"], "exposure_criteria.exposure_config", warehouse_native_allowed=True
            )

        if exposure_criteria.get("activation_config") is not None:
            cls._validate_exposure_config_shape(
                exposure_criteria["activation_config"], "exposure_criteria.activation_config"
            )
            exposure_config = exposure_criteria.get("exposure_config")
            if isinstance(exposure_config, dict) and not cls._is_default_exposure_config(exposure_config):
                raise ValidationError(
                    "exposure_criteria.activation_config requires the default exposure event; "
                    "remove either the custom exposure_config or the activation_config."
                )

    @classmethod
    def _is_default_exposure_config(cls, exposure_config: dict) -> bool:
        """A config naming a default exposure event is the stored default, not a custom exposure
        (same convention as get_exposure_config_params_for_builder)."""
        kind = exposure_config.get("kind", "ExperimentEventExposureConfig")
        return kind == "ExperimentEventExposureConfig" and exposure_config.get("event") in (
            DEFAULT_EXPOSURE_EVENT,
            EXPERIMENT_EXPOSURE_EVENT,
        )

    @classmethod
    def _validate_exposure_config_shape(
        cls, exposure_config: object, field_path: str, *, warehouse_native_allowed: bool = False
    ) -> None:
        if not isinstance(exposure_config, dict):
            raise ValidationError(
                f"{field_path} must be an object, got {type(exposure_config).__name__}. {cls.EXPOSURE_CONFIG_HINT}"
            )

        # `kind` is optional; missing kind defaults to ExperimentEventExposureConfig
        # to mirror the pydantic Literal default on that model.
        kind = exposure_config.get("kind", "ExperimentEventExposureConfig")
        if kind == "ExperimentWarehouseNativeExposureConfig" and warehouse_native_allowed:
            cls._validate_exposure_config_model(
                ExperimentWarehouseNativeExposureConfig, exposure_config, field_path, kind
            )
            return
        if kind not in cls.EXPOSURE_CONFIG_KINDS:
            raise ValidationError(
                f"{field_path}.kind must be one of "
                f"{list(cls.EXPOSURE_CONFIG_KINDS)}, got {cls._safe_repr(kind)}. "
                f"{cls.EXPOSURE_CONFIG_HINT}"
            )

        model_cls = ActionsNode if kind == "ActionsNode" else ExperimentEventExposureConfig
        cls._validate_exposure_config_model(model_cls, exposure_config, field_path, kind)

    @classmethod
    def _validate_exposure_config_model(
        cls, model_cls: type[pydantic.BaseModel], exposure_config: dict, field_path: str, kind: object
    ) -> None:
        try:
            model_cls.model_validate(exposure_config)
        except pydantic.ValidationError as e:
            # Surface only the field locations and error types from pydantic — not the
            # echoed `input` and `url` fields, which would reflect arbitrary user data
            # back into the response.
            safe_errors = [
                {"loc": err.get("loc"), "type": err.get("type"), "msg": err.get("msg")} for err in e.errors()
            ]
            raise ValidationError(
                f"Invalid {field_path} (kind={cls._safe_repr(kind)}): {safe_errors}. {cls.EXPOSURE_CONFIG_HINT}"
            )

    @staticmethod
    def validate_experiment_metrics(metrics: list | None) -> None:
        """Validate metric payloads accepted by the API layer."""
        if metrics is None:
            return

        if not isinstance(metrics, list):
            raise ValidationError("Metrics must be a list")

        for i, metric in enumerate(metrics):
            parse_and_validate_metric(metric, error_prefix=f"Invalid metric at index {i}: ")

    VALID_STATS_METHODS = {"bayesian", "frequentist"}

    EXPERIMENT_ORDER_ALLOWLIST = {
        "created_at",
        "-created_at",
        "created_by",
        "-created_by",
        "updated_at",
        "-updated_at",
        "name",
        "-name",
        "start_date",
        "-start_date",
        "end_date",
        "-end_date",
        "duration",
        "-duration",
        "status",
        "-status",
        "conclusion",
        "-conclusion",
    }

    @classmethod
    def validate_stats_config(cls, stats_config: dict | None, variant_keys: list[str] | None = None) -> None:
        """Validate stats_config shape, method value, and baseline variant key.

        When ``variant_keys`` is provided, a ``baseline_variant_key`` set in
        ``stats_config`` must be one of them. When ``variant_keys`` is None/empty,
        baseline validation is skipped (the caller couldn't supply the keys).
        Absence of ``baseline_variant_key`` is always valid (downstream defaults to
        'control' when present, else the first variant — see get_baseline_variant_key).
        """
        if not stats_config:
            return
        method = stats_config.get("method")
        if method is not None and method not in cls.VALID_STATS_METHODS:
            raise ValidationError(
                f"Invalid stats method: '{method}'. Must be one of: {', '.join(sorted(cls.VALID_STATS_METHODS))}"
            )
        baseline_variant_key = stats_config.get("baseline_variant_key")
        if baseline_variant_key is not None and variant_keys and baseline_variant_key not in variant_keys:
            raise ValidationError(
                f"Invalid baseline_variant_key: '{baseline_variant_key}'. "
                f"Must be one of: {', '.join(sorted(variant_keys))}"
            )

    @staticmethod
    def _materialize_baseline_variant_key(
        stats_config: dict | None, variant_keys: list[str], *, current_variant_keys: list[str] | None = None
    ) -> dict | None:
        """Pin the inferred baseline for control-less variant sets.

        Without 'control' among the variants the implicit default is the first variant,
        which is order-sensitive — a later reorder of the same keys would silently move
        the baseline under historical results. Persisting the key at write time makes
        the choice explicit and visible to API/frontend consumers. With 'control'
        present the default is order-independent, so absence is left as-is.

        ``current_variant_keys`` is the pre-update variant set: the pinned key is the
        baseline currently in effect (a [A, B] → [B, A] reorder keeps A), not the first
        key of the new order. When the current baseline does not survive into
        ``variant_keys``, nothing is pinned — the launch paths pin against the flag's
        final variant set instead.

        Contract: returns ``stats_config`` itself (the same object) when nothing is
        pinned, and a new dict only when a baseline was pinned. Callers rely on this
        identity (``result is not stats_config``) to detect a pin — every no-op branch
        must keep returning the input object, never an equal copy.
        """
        if (stats_config or {}).get("baseline_variant_key"):
            return stats_config
        if not variant_keys or CONTROL_VARIANT_KEY in variant_keys:
            return stats_config
        baseline = get_baseline_variant_key(stats_config, current_variant_keys or variant_keys)
        if baseline not in variant_keys:
            return stats_config
        return {**(stats_config or {}), "baseline_variant_key": baseline}

    @staticmethod
    def strip_feature_flag_config(parameters: dict | None) -> dict | None:
        """Return ``parameters`` without the feature-flag config keys, so they are not stored in the
        deprecated column. Callers consume those keys earlier to build/sync the flag; reads
        re-derive them from it. Returns a new dict, leaving the caller's input untouched."""
        if not parameters:
            return parameters
        return {k: v for k, v in parameters.items() if k not in FEATURE_FLAG_CONFIG_KEYS}

    @staticmethod
    def feature_flag_config_from_parameters(parameters: dict | None) -> dict | None:
        """Translate deprecated ``parameters`` flag-config keys into a ``feature_flag`` config object
        (the flag's native write shape), or ``None`` when ``parameters`` carries no flag config.

        This is the reverse of the read projection. It lets a caller that hands the service deprecated
        flag config through ``parameters`` — a direct service caller, or ExperimentSerializer's
        deprecated-parameters copy-forward — flow through the single gated flag-write path. The
        serializer strips these keys from ``parameters`` before calling ``update_experiment``, so on
        the HTTP path this returns ``None`` and the explicit ``feature_flag`` config is used instead."""
        if not parameters:
            return None
        flag_config = {key: parameters[key] for key in FEATURE_FLAG_CONFIG_KEYS if key in parameters}
        if not flag_config:
            return None
        filters: dict[str, Any] = {}
        if "feature_flag_variants" in flag_config:
            filters["multivariate"] = {"variants": flag_config["feature_flag_variants"]}
        if flag_config.get("rollout_percentage") is not None:
            filters["groups"] = [{"properties": [], "rollout_percentage": flag_config["rollout_percentage"]}]
        if "aggregation_group_type_index" in flag_config:
            filters["aggregation_group_type_index"] = flag_config["aggregation_group_type_index"]
        if "feature_flag_payloads" in flag_config:
            filters["payloads"] = flag_config["feature_flag_payloads"]
        config: dict[str, Any] = {}
        if filters:
            config["filters"] = filters
        if "ensure_experience_continuity" in flag_config:
            config["ensure_experience_continuity"] = flag_config["ensure_experience_continuity"]
        return config or None

    @staticmethod
    def _parameters_with_variant_detail(experiment: Experiment) -> dict[str, Any]:
        """Parameters for analytics events: the stored column carries no flag config, so attach
        the variant detail event consumers expect from the linked flag."""
        try:
            variants = experiment_variants(experiment)
        except ExperimentRuleError:
            variants = []
        return {**(experiment.parameters or {}), "feature_flag_variants": variants}

    @staticmethod
    def _reject_rule_linked(
        experiment: Experiment, action: str, *, instead: str = "Change the rule on the feature flag instead."
    ) -> None:
        """Refuse an action that would write the linked flag as a config version 1 document, or that
        reads the flag's release conditions. A rule-linked experiment's flag is changed on the flag."""
        if experiment.is_rule_linked:
            message = f"This experiment runs on a feature flag rule, and {action} is not supported for it yet."
            raise ValidationError(f"{message} {instead}".strip())

    @staticmethod
    def _flag_variants(experiment: Experiment) -> list[dict]:
        """The experiment's variants, for a write that validates against them. A rule-linked experiment
        whose rule cannot be read fails the write with the reason."""
        try:
            return experiment_variants(experiment)
        except (ExperimentRuleError, ConfigFormatError) as error:
            if not experiment.is_rule_linked:
                raise
            raise ValidationError(f"This experiment's feature flag rule can't be read: {error}") from error

    @staticmethod
    def _flag_config_variants(feature_flag_config: dict | None) -> list | None:
        """Variants carried by a ``feature_flag`` config object, or None when it omits them.

        None means "not mentioned" (PATCH: preserve the flag's current variants); a list means the
        caller is setting the variant set explicitly.
        """
        multivariate = ((feature_flag_config or {}).get("filters") or {}).get("multivariate")
        if isinstance(multivariate, dict) and "variants" in multivariate:
            return multivariate["variants"]
        return None

    @staticmethod
    def _variant_keys(variants: list | None) -> list[str]:
        """Extract variant keys from a feature_flag_variants list, skipping malformed entries."""
        return [variant["key"] for variant in (variants or []) if isinstance(variant, dict)]

    @classmethod
    def _resolved_variant_keys(cls, experiment: Experiment, feature_flag_config: dict | None) -> list[str]:
        """Variant keys the experiment will have after this update.

        Prefer the variants the feature_flag config sets; otherwise resolve from the linked flag,
        which is the source of truth for variants.
        """
        update_variants = cls._flag_config_variants(feature_flag_config)
        if update_variants is None:
            update_variants = cls._flag_variants(experiment) if experiment.feature_flag else []
        return cls._variant_keys(update_variants)

    @staticmethod
    def validate_no_duplicate_metric_uuids(*metric_lists: list | None) -> None:
        """Reject metrics with duplicate UUIDs across all provided metric lists."""
        seen: set[str] = set()
        for metrics in metric_lists:
            if not metrics:
                continue
            for metric in metrics:
                if not isinstance(metric, dict):
                    continue
                uuid = metric.get("uuid")
                if uuid is not None:
                    if uuid in seen:
                        raise ValidationError(f"Duplicate metric UUID: '{uuid}'. Each metric must have a unique UUID.")
                    seen.add(uuid)

    @staticmethod
    def validate_saved_metrics_ids(saved_metrics_ids: list | None, team_id: int) -> None:
        """Validate saved metric references accepted by the API layer."""
        if saved_metrics_ids is None:
            return

        if not isinstance(saved_metrics_ids, list):
            raise ValidationError("Saved metrics must be a list")

        for i, saved_metric in enumerate(saved_metrics_ids):
            if not isinstance(saved_metric, dict):
                raise ValidationError("Saved metric must be an object")
            if "id" not in saved_metric:
                raise ValidationError("Saved metric must have an id")
            # The save-time compile finds a link's shared metric by `str(id)`, so another spelling would skip it.
            saved_metric_id = saved_metric["id"]
            if isinstance(saved_metric_id, bool) or not (
                isinstance(saved_metric_id, int)
                or (
                    isinstance(saved_metric_id, str)
                    and saved_metric_id.isdecimal()
                    and saved_metric_id == str(int(saved_metric_id))
                )
            ):
                raise ValidationError("Saved metric id must be an integer")
            if "metadata" in saved_metric and not isinstance(saved_metric["metadata"], dict):
                raise ValidationError("Metadata must be an object")
            if "metadata" in saved_metric and "type" not in saved_metric["metadata"]:
                raise ValidationError("Metadata must have a type key")
            if "metadata" in saved_metric:
                validate_saved_metric_link_overrides(
                    saved_metric["metadata"], error_prefix=f"Invalid saved metric metadata at index {i}: "
                )

        saved_metrics = ExperimentSavedMetric.objects.filter(
            id__in=[saved_metric["id"] for saved_metric in saved_metrics_ids],
            team_id=team_id,
        )
        if saved_metrics.count() != len(saved_metrics_ids):
            raise ValidationError("Saved metric does not exist or does not belong to this project")

        # A linked legacy shared metric turns the whole experiment legacy, which hides all of its results.
        legacy_names = sorted(saved_metrics.filter(query__kind__in=LEGACY_METRIC_KINDS).values_list("name", flat=True))
        if legacy_names:
            raise ValidationError(
                f"Legacy shared metrics can't be added to an experiment: {', '.join(legacy_names)}. "
                "Use a shared metric of kind 'ExperimentMetric' instead."
            )

    @staticmethod
    def saved_metric_calculation_keys(experiment: Experiment) -> dict[int, str]:
        """The calculation key of each saved metric linked to the experiment, by link id.

        The API response stamps these keys as the saved metrics' `fingerprint`, so the chart reads the rows
        the daily workflow wrote. The links come from the caller's prefetch when it has one, and the team's
        experiment settings take one query.
        """
        return saved_metric_calculation_keys(experiment, ExperimentCalculationSettings.from_experiment(experiment))

    def validate_metric_event_names(
        self, metrics: list[dict] | None, *, known_event_names: set[str] | None = None
    ) -> None:
        """Validate that all EventsNode event names have been seen by this project.

        The frontend event picker already prevents selecting unknown events, so an
        unrecognized name coming through the API is almost certainly a typo.
        Callers that intentionally reference not-yet-ingested events (e.g. setting up
        an experiment before deploying the emitting code) can pass
        ``allow_unknown_events=True`` to bypass this check.

        ``known_event_names`` exempts names the caller has established are already in
        use, so an update can be checked for what it introduces rather than for
        everything it resends. See ``update_experiment``.

        The lookup is `defined_event_names`, which the experiment health checks
        also read. They count only the definitions that ingestion has seen, but
        this accepts the events Wizard planned, so they can be picked before the
        code that sends them ships.
        """
        all_event_names, _ = extract_entity_nodes(metrics)
        event_names = all_event_names - known_event_names if known_event_names else all_event_names
        if not event_names:
            return

        project_id = self.team.project_id
        unknown = event_names - defined_event_names(project_id, event_names)
        if unknown:
            # Capture the rejected payload shape so we can identify clients
            # that send malformed metrics (e.g. event="").
            logger.warning(
                "experiment_metric_event_validation_rejected",
                team_id=self.team.id,
                project_id=project_id,
                unknown_events=sorted(unknown),
                all_extracted_events=sorted(all_event_names),
                metrics_count=len(metrics) if metrics else 0,
            )
            unknown_str = ", ".join(f"'{name}'" for name in sorted(unknown))
            raise ValidationError(
                f"Event(s) {unknown_str} not found. "
                "No events with these names have been ingested by this project. "
                "If you meant a different event, please correct it. "
                "Only if the user has explicitly confirmed they want to proceed with "
                "the unknown event (e.g. they will instrument it shortly), "
                "call again with allow_unknown_events=True. "
                "Do not flip the flag silently to bypass this check."
            )

    @transaction.atomic
    def create_experiment(
        self,
        name: str,
        feature_flag_key: str,
        *,
        description: str = "",
        type: str = "product",
        parameters: dict | None = None,
        feature_flag_config: dict | None = None,
        running_time_calculation: dict | None = None,
        excluded_variants: list[str] | None = None,
        metrics: list[dict] | None = None,
        metrics_secondary: list[dict] | None = None,
        secondary_metrics: list[dict] | None = None,
        stats_config: dict | None = None,
        exposure_criteria: dict | None = None,
        holdout: ExperimentHoldout | None = None,
        saved_metrics_ids: list[dict] | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        primary_metrics_ordered_uuids: list[str] | None = None,
        secondary_metrics_ordered_uuids: list[str] | None = None,
        create_in_folder: str | None = None,
        filters: dict | None = None,
        scheduling_config: dict | None = None,
        only_count_matured_users: bool | None = None,
        archived: bool = False,
        deleted: bool = False,
        conclusion: str | None = None,
        conclusion_comment: str | None = None,
        repository: str | None = None,
        serializer_context: dict | None = None,
        event_source: EventSource | None = None,
        allow_unknown_events: bool = False,
        creation_mode: ExperimentCreationMode = "new",
        analytics_properties: dict[str, Any] | None = None,
        feature_flag_rule_id: Any | None = None,
    ) -> Experiment:
        """Create experiment with full validation and defaults.

        When ``feature_flag_key`` names an existing flag that has rules (config version 2), the
        experiment links one experiment rule of it: the one ``feature_flag_rule_id`` names, or the
        flag's only experiment rule. It then analyses that rule and never writes the flag.
        """
        # Seed the dedup set with uuids the inline metrics must not collide with:
        # - any saved-metric uuids referenced via saved_metrics_ids (their query.uuid
        #   appears in the ordering arrays, so any inline copy must be regenerated).
        # Then share ``seen`` across primary + secondary so a uuid present on one
        # list can't collide with the other. Regenerated dups don't need an
        # ordering remap: the kept incumbent still uses the original uuid, so any
        # ordering reference to it remains valid. The regenerated uuid is appended
        # to ordering by the loop below as a brand-new entry.
        seen_metric_uuids: set[str] = self._collect_saved_metric_uuids(saved_metrics_ids)
        metrics = self._assign_uuids_to_metrics(metrics, seen=seen_metric_uuids)
        metrics_secondary = self._assign_uuids_to_metrics(metrics_secondary, seen=seen_metric_uuids)
        self.validate_running_time_calculation(running_time_calculation)
        self.validate_excluded_variants(excluded_variants)
        running_time_calculation = running_time_calculation or {}
        self.validate_experiment_metrics(metrics)
        self.validate_experiment_metrics(metrics_secondary)
        validate_metric_action_ids(metrics, self.team, user=self.user)
        validate_metric_action_ids(metrics_secondary, self.team, user=self.user)
        validate_metric_action_ids(
            self._collect_saved_metric_queries(saved_metrics_ids), self.team, user=self.user, require_existing=False
        )
        if not allow_unknown_events:
            self.validate_metric_event_names(metrics)
            self.validate_metric_event_names(metrics_secondary)
        validate_warehouse_metrics(
            [
                *(metrics or []),
                *(metrics_secondary or []),
                *self._collect_saved_metric_queries(saved_metrics_ids),
            ],
            team=self.team,
            user=self.user,
        )
        validate_experiment_warehouse_native_sources(
            exposure_criteria=exposure_criteria,
            metrics=[
                *(metrics or []),
                *(metrics_secondary or []),
                *self._collect_saved_metric_queries(saved_metrics_ids),
            ],
            team=self.team,
            user=self.user,
        )
        self.validate_saved_metrics_ids(saved_metrics_ids, self.team.id)
        is_draft = start_date is None
        self._reject_live_create_under_launch_policy(is_draft)

        ensured = self._ensure_feature_flag(
            feature_flag_key=feature_flag_key,
            experiment_name=name,
            feature_flag_config=feature_flag_config,
            holdout=holdout,
            is_draft=is_draft,
            create_in_folder=create_in_folder,
            serializer_context=serializer_context,
            feature_flag_rule_id=feature_flag_rule_id,
        )
        feature_flag, used_variants, rule = ensured.feature_flag, ensured.variants, ensured.rule
        if rule is not None:
            self._validate_rule_linked_create(
                type=type, holdout=holdout, exposure_criteria=exposure_criteria, is_draft=is_draft
            )

        # Validate the baseline against the variants the flag actually ends up with.
        # used_variants reflects DEFAULT_VARIANTS / an existing linked flag, which the
        # raw parameters payload may omit. This runs inside the @transaction.atomic
        # create, so a raise rolls back the just-created flag.
        used_variant_keys = self._variant_keys(used_variants)
        self.validate_stats_config(stats_config, used_variant_keys)

        self._assert_web_experiment_has_control(type, used_variant_keys)

        stats_config = self._materialize_baseline_variant_key(stats_config, used_variant_keys)

        # Validate excluded_variants against the variants the flag actually ends up with,
        # mirroring the baseline check above. Resolving against the flag (not the request
        # payload) is what lets the excluded_variants path skip re-sending feature_flag_variants.
        if excluded_variants:
            baseline_key = get_baseline_variant_key(stats_config, used_variant_keys)
            self._validate_excluded_variant_keys(excluded_variants, used_variant_keys, baseline_key)

        team_config = self._get_team_experiments_config()
        stats_config = self._apply_stats_config_defaults(stats_config, team_config)
        exposure_criteria = self._apply_exposure_criteria_defaults(exposure_criteria)

        if only_count_matured_users is None:
            only_count_matured_users = team_config.default_only_count_matured_users
        # Warehouse rows have no conversion window the statement can wait out, and a team default of "on" would
        # make every warehouse-native metric refuse to run. The save stores the setting off, as for test accounts.
        if warehouse_native_exposure_config(exposure_criteria) is not None:
            only_count_matured_users = False

        # A duplicate or a copy keeps the source's value, including "none", so it stays like its source.
        if creation_mode == "new":
            running_time_calculation = self._with_default_effect(running_time_calculation, parameters, team_config)

        calculation_settings = ExperimentCalculationSettings.from_configuration(
            team=self.team,
            feature_flag=feature_flag,
            start_date=start_date,
            stats_config=stats_config,
            exposure_criteria=exposure_criteria,
            only_count_matured_users=only_count_matured_users,
            excluded_variants=excluded_variants,
            team_config=team_config,
            rule=rule,
        )
        if metrics is not None:
            metrics = stamp_calculation_keys(metrics, "primary", calculation_settings)
        if metrics_secondary is not None:
            metrics_secondary = stamp_calculation_keys(metrics_secondary, "secondary", calculation_settings)

        self.validate_no_duplicate_metric_uuids(metrics, metrics_secondary)

        create_kwargs: dict[str, Any] = {
            "team": self.team,
            "created_by": self.user,
            "feature_flag": feature_flag,
            "name": name,
            "description": description,
            "type": type,
            # Flag config lives only on the flag (built by _ensure_feature_flag from
            # feature_flag_config); `parameters` carries experiment-own keys only.
            "parameters": parameters,
            "running_time_calculation": running_time_calculation,
            "excluded_variants": excluded_variants,
            "metrics": metrics if metrics is not None else [],
            "metrics_secondary": metrics_secondary if metrics_secondary is not None else [],
            "secondary_metrics": secondary_metrics if secondary_metrics is not None else [],
            "stats_config": stats_config,
            "exposure_criteria": exposure_criteria,
            "holdout": holdout,
            "start_date": start_date,
            "end_date": end_date,
            "filters": filters if filters is not None else {},
            "primary_metrics_ordered_uuids": primary_metrics_ordered_uuids,
            "secondary_metrics_ordered_uuids": secondary_metrics_ordered_uuids,
            "scheduling_config": scheduling_config,
            "only_count_matured_users": only_count_matured_users,
            "archived": archived,
            "deleted": deleted,
            "conclusion": conclusion,
            "conclusion_comment": conclusion_comment,
            "repository": repository,
        }
        if rule is not None:
            create_kwargs["feature_flag_rule_id"] = UUID(rule.rule_id)
        if create_in_folder is not None:
            create_kwargs["_create_in_folder"] = create_in_folder

        experiment = Experiment.objects.create(**create_kwargs)

        if type == "web":
            self._apply_web_variants(experiment, used_variants)

        if saved_metrics_ids:
            self._sync_saved_metrics(experiment, saved_metrics_ids, serializer_context)
            # A shared metric edit waits for this transaction, so it sees the new links and compiles against them.
            self._lock_saved_metrics([link["id"] for link in saved_metrics_ids])

        compiler = metric_compiler_for(experiment, user=self.user)
        if not enforce_metrics_compile(
            compiler, [metric.definition for metric in get_effective_experiment_metrics(experiment)]
        ):
            enforce_exposure_compile(compiler)

        # Defer the analytics capture until after commit so create_experiment's @transaction.atomic
        # doesn't hold posthog_experiment / posthog_filesystem locks open across an external SDK call.
        transaction.on_commit(
            lambda: self._report_experiment_created_safe(
                experiment,
                serializer_context=serializer_context,
                event_source=event_source,
                allow_unknown_events=allow_unknown_events,
                creation_mode=creation_mode,
                analytics_properties=analytics_properties,
            )
        )

        return experiment

    def _report_experiment_created_safe(
        self,
        experiment: Experiment,
        *,
        serializer_context: dict | None,
        event_source: EventSource | None,
        allow_unknown_events: bool,
        creation_mode: ExperimentCreationMode,
        analytics_properties: dict[str, Any] | None = None,
    ) -> None:
        # Post-commit: the experiment is already persisted, so analytics failures must not break the request.
        try:
            self._report_experiment_created(
                experiment,
                serializer_context=serializer_context,
                event_source=event_source,
                allow_unknown_events=allow_unknown_events,
                creation_mode=creation_mode,
                analytics_properties=analytics_properties,
            )
            if experiment.start_date is not None and not _is_imported_concluded(experiment):
                self._report_experiment_launched(
                    experiment,
                    launch_path="create_request",
                    request=serializer_context.get("request") if serializer_context else None,
                    event_source=event_source,
                )
        except Exception:
            logger.exception("experiment_created_analytics_failed", experiment_id=experiment.id)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _report_lifecycle_event(
        self,
        experiment: Experiment,
        event_name: str,
        *,
        request: Any | None,
        extra_metadata: dict[str, Any] | None = None,
        event_source: EventSource | None = None,
    ) -> None:
        """Emit a lifecycle analytics event with the experiment's standard metadata.

        No-ops for a caller that has neither a ``request`` nor an ``event_source``.
        ``report_user_action`` is referenced as a module-level name so tests can patch it at this
        module's path.
        """
        if request is None and event_source is None:
            return
        metadata = experiment.get_analytics_metadata()
        if extra_metadata:
            metadata.update(extra_metadata)
        if event_source is not None:
            metadata["source"] = event_source
        report_user_action(self.user, event_name, metadata, team=experiment.team, request=request)

    def _report_experiment_created(
        self,
        experiment: Experiment,
        *,
        serializer_context: dict | None,
        event_source: EventSource | None,
        allow_unknown_events: bool = False,
        creation_mode: ExperimentCreationMode,
        analytics_properties: dict[str, Any] | None = None,
    ) -> None:
        request = serializer_context.get("request") if serializer_context else None
        if request is None and event_source is None:
            return

        analytics_metadata = experiment.get_analytics_metadata()
        analytics_metadata["creation_mode"] = creation_mode
        analytics_metadata["is_imported"] = _is_imported_concluded(experiment)
        if experiment.start_date is not None:
            analytics_metadata["start_date"] = experiment.start_date.isoformat()
        if experiment.end_date is not None:
            analytics_metadata["end_date"] = experiment.end_date.isoformat()
        if event_source is not None:
            analytics_metadata["source"] = event_source
        if allow_unknown_events:
            analytics_metadata["allow_unknown_events"] = True
        if request is not None:
            analytics_metadata.update(_deprecated_fields_in_request(request))
        if analytics_properties:
            analytics_metadata.update(analytics_properties)

        report_user_action(
            self.user,
            "experiment created",
            analytics_metadata,
            team=experiment.team,
            request=request,
        )

    def _report_experiment_launched(
        self,
        experiment: Experiment,
        *,
        launch_path: ExperimentLaunchPath,
        request: Any | None = None,
        event_source: EventSource | None = None,
    ) -> None:
        # Every path saves the launch before it reports it, so an analytics failure must not fail the request.
        try:
            flag_age = timezone.now() - experiment.feature_flag.created_at
            # No health check reads a feature flag rule yet, so a rule-linked launch reports no findings. The findings
            # go to PostHog's own analytics, not to the launcher, so the flag's calls are read whatever the launcher may
            # query.
            health_context = (
                None if experiment.is_rule_linked else load_health_context(experiment, can_read_flag_calls=True)
            )
            # Every launch reports the findings it leaves open, also for a launcher who has no health findings.
            findings = (
                evaluate_health(health_context, EXPERIMENT_HEALTH_CHECKS).findings if health_context is not None else ()
            )
            self._report_lifecycle_event(
                experiment,
                "experiment launched",
                request=request,
                event_source=event_source,
                extra_metadata={
                    "launch_date": experiment.start_date.isoformat() if experiment.start_date else None,
                    "launch_path": launch_path,
                    "is_backdated": experiment.start_date is not None
                    and timezone.now() - experiment.start_date > BACKDATED_LAUNCH_THRESHOLD,
                    "flag_age_seconds": int(flag_age.total_seconds()),
                    # The launch doesn't move `last_called_at`, so this is the state before the launch, and the only
                    # time it is recorded: a later call overwrites it. None when the organization's calls can't be read.
                    "flag_called_before_launch": health_context.flag_called if health_context is not None else None,
                    "health_finding_codes": [finding.code.value for finding in findings],
                    # pinned: `code:subcode`, as on `experiment viewed`. The code prefix keeps a subcode
                    # unambiguous when two codes use the same subcode.
                    "health_finding_subcodes": [
                        f"{finding.code.value}:{finding.subcode}" for finding in findings if finding.subcode
                    ],
                    "health_findings": [_tracked_health_finding(finding) for finding in findings],
                    "health_finding_count": len(findings),
                },
            )
        except Exception:
            logger.exception("experiment_launched_analytics_failed", experiment_id=experiment.id)

    @staticmethod
    def _notify_experiment_launched(experiment: Experiment) -> None:
        responses = experiment_launched.send_robust(
            sender=Experiment, team_id=experiment.team_id, experiment_id=experiment.id
        )
        for receiver, response in responses:
            if isinstance(response, Exception):
                logger.error(
                    "experiment_launched_receiver_failed",
                    receiver=getattr(receiver, "__qualname__", repr(receiver)),
                    experiment_id=experiment.id,
                    exc_info=response,
                )

    def _ensure_feature_flag(
        self,
        feature_flag_key: str,
        experiment_name: str,
        feature_flag_config: dict | None,
        holdout: ExperimentHoldout | None,
        is_draft: bool,
        create_in_folder: str | None,
        serializer_context: dict | None,
        feature_flag_rule_id: Any | None = None,
    ) -> "_EnsuredFlag":
        """Resolve existing flag or create a new one.

        ``feature_flag_config`` is the flag's own write shape
        (``{filters: {multivariate, groups, aggregation_group_type_index, payloads},
        ensure_experience_continuity}``); a new flag is built from it plus defaults.
        """
        existing_flag = FeatureFlag.objects.filter(key=feature_flag_key, team_id=self.team.id).first()

        if existing_flag:
            # Not in _validate_existing_flag: launch calls that too, on a flag this experiment
            # already owns.
            assert_flag_available_for(existing_flag, product=FLAG_OWNER_EXPERIMENT, links_a_rule=True)
            self._assert_flag_access(
                existing_flag,
                next_step="It can't be used for an experiment. Pick a different flag key, or ask someone with flag access.",
            )
            if detect_config_format(existing_flag.filters).kind == "v2":
                rule = self._resolve_rule_to_link(existing_flag, feature_flag_rule_id)
                return _EnsuredFlag(feature_flag=existing_flag, variants=rule.variants, rule=rule)
            if feature_flag_rule_id is not None:
                raise ValidationError(
                    f"feature_flag_rule_id names a rule, and the feature flag {existing_flag.key} has no rules."
                )
            self._validate_existing_flag(existing_flag)
            variants = existing_flag.variants or list(DEFAULT_VARIANTS)
            return _EnsuredFlag(feature_flag=existing_flag, variants=variants)

        if feature_flag_rule_id is not None:
            raise ValidationError(
                "feature_flag_rule_id names a rule of an existing feature flag, and no feature flag has the key "
                f"{feature_flag_key}."
            )

        self._assert_flag_access()

        config = feature_flag_config or {}
        config_filters = config.get("filters") or {}
        variants = self._flag_config_variants(config) or []

        groups = config_filters.get("groups")
        experiment_rollout_percentage = DEFAULT_ROLLOUT_PERCENTAGE
        if groups and groups[0].get("rollout_percentage") is not None:
            experiment_rollout_percentage = groups[0]["rollout_percentage"]

        # `groups` and `multivariate` are normalized (the experiment input surface restricts
        # groups to a single rollout-only entry, and an experiment flag always has variants).
        # `aggregation_group_type_index` is seeded to None so person-level aggregation stays
        # the default when the config omits it; the spread overrides the seed when present.
        # Every other validated filters key — payloads (variant_key -> JSON string, e.g.
        # prompt experiments map each variant to {"prompt_name": ..., "prompt_version": ...})
        # and any future key — is applied as-is so nothing the serializer accepted is
        # silently dropped.
        feature_flag_filters = _apply_holdout(
            {
                "aggregation_group_type_index": None,
                **{k: v for k, v in config_filters.items() if k not in ("groups", "multivariate")},
                "groups": [{"properties": [], "rollout_percentage": experiment_rollout_percentage}],
                "multivariate": {"variants": variants or list(DEFAULT_VARIANTS)},
            },
            holdout,
        )

        feature_flag_data: dict[str, Any] = {
            "key": feature_flag_key,
            "name": f"Feature Flag for Experiment {experiment_name}",
            "filters": feature_flag_filters,
            "active": not is_draft,
            "creation_context": "experiments",
        }
        if config.get("ensure_experience_continuity") is not None:
            feature_flag_data["ensure_experience_continuity"] = config["ensure_experience_continuity"]
        else:
            feature_flag_data["ensure_experience_continuity"] = self.team.flags_persistence_default or False
        if create_in_folder is not None:
            feature_flag_data["_create_in_folder"] = create_in_folder

        feature_flag = create_flag(
            feature_flag_data,
            team=self.team,
            user=self.user,
            request=(serializer_context or {}).get("request"),
        )

        return _EnsuredFlag(feature_flag=feature_flag, variants=variants or list(DEFAULT_VARIANTS))

    def _resolve_rule_to_link(self, feature_flag: FeatureFlag, requested_rule_id: Any | None) -> ExperimentRuleConfig:
        """The experiment rule of a config version 2 flag that a new experiment links.

        Without a requested ID the flag must have exactly one experiment rule. A rule runs one experiment,
        so a rule that an experiment already holds is refused, also when that experiment is deleted: its
        exposures carry the same rule ID.
        """
        try:
            rule_ids = experiment_rule_ids(feature_flag.filters or {})
            if requested_rule_id is not None:
                rule_id = str(requested_rule_id)
            elif len(rule_ids) == 1:
                rule_id = rule_ids[0]
            elif not rule_ids:
                raise ValidationError(
                    f"The feature flag {feature_flag.key} has no experiment rule. Add one to the flag first."
                )
            else:
                raise ValidationError(
                    f"The feature flag {feature_flag.key} has {len(rule_ids)} experiment rules. "
                    f"Name one with feature_flag_rule_id: {', '.join(rule_ids)}."
                )
            rule = experiment_rule_from_snapshot(build_rule_snapshot(feature_flag, rule_id))
        except ExperimentRuleError as error:
            raise ValidationError(str(error)) from error
        eligibility_error = experiment_eligibility_error(rule.variants)
        if eligibility_error:
            raise ValidationError(eligibility_error)
        holder = Experiment.objects.filter(feature_flag_rule_id=rule.rule_id).only("id", "team_id").first()
        if holder is not None:
            named = f"experiment {holder.id}" if holder.team_id == self.team.id else "another experiment"
            raise ValidationError(
                f"The rule {rule.rule_id} of the feature flag {feature_flag.key} already belongs to {named}. "
                "A rule runs one experiment. Add another experiment rule to the flag for a new experiment."
            )
        return rule

    @staticmethod
    def _validate_rule_linked_create(
        *, type: str, holdout: ExperimentHoldout | None, exposure_criteria: dict | None, is_draft: bool
    ) -> None:
        """What a new experiment on a feature flag rule cannot have yet."""
        if type == "web":
            raise ValidationError("A web experiment cannot run on a feature flag rule.")
        if holdout is not None:
            raise ValidationError(
                "A shared holdout cannot apply to an experiment on a feature flag rule. "
                "Set the holdout on the rule instead."
            )
        if not is_draft:
            raise ValidationError(
                "An experiment on a feature flag rule cannot be created with a start date. "
                "Create it as a draft, then launch it."
            )
        criteria_error = rule_exposure_criteria_error(exposure_criteria)
        if criteria_error is not None:
            raise ValidationError(criteria_error)

    def _reject_live_create_under_launch_policy(self, is_draft: bool) -> None:
        """Refuse creating an already-running experiment when launching one needs approval.

        A create mints the flag before the experiment row exists, so the flag is unowned for that
        instant and `experiment.launch` cannot see it. Gating the create instead is not the
        answer: a change request replays a flag write, and there is no experiment yet for that
        write to belong to. So refuse, and point at the draft-then-launch route, where the launch
        is reviewed.

        Only reachable through the API. The experiment form sends no start date, so every
        experiment it creates is a draft.

        Existence of the policy decides, not evaluation of it, which mirrors the flag API's own
        refusal of a write it cannot send for approval. A caller who could bypass the launch
        approval is refused here too, because the create carries no intent to evaluate conditions
        or a bypass against, and refusing is the direction that cannot leak an unreviewed launch.
        """
        if is_draft:
            return
        organization = self.team.organization
        if not organization.is_feature_available(AvailableFeature.APPROVALS):
            # Without the feature the gate admits every flag write, so there is no review to protect.
            return
        if not scope_by_owner_enabled(organization):
            # The flag family still gates this create until the organization scopes policies by
            # flag owner, so there is nothing for this guard to add.
            return
        if PolicyEngine().get_policy_for_action(LaunchExperimentAction, self.team, organization) is None:
            return
        raise ValidationError(
            "Launching an experiment needs approval in this project. "
            "Create the experiment as a draft, then launch it to request approval."
        )

    def _assert_flag_access(
        self,
        feature_flag: FeatureFlag | None = None,
        *,
        next_step: str = "This experiment can't be changed without it. Ask someone with flag access.",
    ) -> None:
        """Enforce the flag API's own access control before an experiment write touches a flag.

        Every such write reaches the flag facade, which enforces no access control, so without this
        check experiment editor access substitutes for flag access. A caller could adopt a flag they
        are denied, mint one where flag writes are refused, or drive an existing flag's `active`
        state and release targeting through the experiment lifecycle. Pass `feature_flag` to check
        editing that flag, or omit it to check creating a new one. `self.team` is the flag's team on
        every path, including a cross-project copy, which re-instantiates the service against the
        target. This mirrors `assert_feature_flag_rbac_access`, which covers the same two branches
        for early access features.

        Call it before the action's first side effect, not just before the flag write. Freezing
        exposure builds a snapshot cohort first, and a refusal after that point leaves the cohort
        behind.

        Synthetic principals (project secret API keys) and userless system writes bypass
        access control everywhere else, so they are not evaluated here either.
        """
        if not isinstance(self.user, User):
            return
        if feature_flag is not None:
            if not user_can_edit_flag(feature_flag, team=self.team, user=self.user):
                raise PermissionDenied(
                    f"You don't have editor access to the feature flag {feature_flag.key}. {next_step}"
                )
            return
        if not user_can_create_flags(team=self.team, user=self.user):
            raise PermissionDenied(
                "An experiment needs a feature flag, and you don't have access to create feature flags. "
                "Ask someone with flag access."
            )

    def _validate_existing_flag(self, feature_flag: FeatureFlag) -> None:
        """Validate that an existing feature flag is suitable for experiment use."""
        error = experiment_eligibility_error(feature_flag.variants)
        if error:
            raise ValidationError(error)

    @staticmethod
    def _assert_web_experiment_has_control(experiment_type: str | None, variant_keys: list[str]) -> None:
        """The toolbar editor and WebExperimentsAPISerializer hard-require a 'control'
        variant, so a control-less web experiment could never be edited or saved from
        the toolbar. Enforced on create, update, and launch."""
        if experiment_type == "web" and CONTROL_VARIANT_KEY not in variant_keys:
            raise ValidationError("Web experiments require a variant with key 'control'")

    def _assert_flag_not_deleted_for_launch(self, feature_flag: FeatureFlag) -> None:
        """A deleted flag distributes no traffic, so an experiment can never go live on it."""
        if feature_flag.deleted:
            raise ValidationError("Experiment cannot be launched because its feature flag has been deleted.")

    def _validate_flag_for_launch(self, experiment: Experiment, feature_flag: FeatureFlag) -> None:
        """Flag guards shared by launch_experiment and the PATCH(start_date) launch path.

        The flag can drift after create (edited directly through the flags API), so launch
        re-checks everything create enforced: not deleted, experiment-eligible variants,
        and the web-only 'control' requirement.
        """
        self._assert_flag_not_deleted_for_launch(feature_flag)
        self._validate_existing_flag(feature_flag)
        self._assert_web_experiment_has_control(experiment.type, self._variant_keys(feature_flag.variants))

    def _validate_rule_for_launch(self, experiment: Experiment, feature_flag: FeatureFlag) -> None:
        """The launch guards of a rule-linked experiment. Its rule can change after the create, so the
        launch reads it again: it must still be an experiment rule of the flag with a usable variant set."""
        self._assert_flag_not_deleted_for_launch(feature_flag)
        eligibility_error = experiment_eligibility_error(self._flag_variants(experiment))
        if eligibility_error:
            raise ValidationError(eligibility_error)
        criteria_error = rule_exposure_criteria_error(experiment.exposure_criteria)
        if criteria_error is not None:
            raise ValidationError(criteria_error)

    @classmethod
    def _locked_rule_snapshot(cls, experiment: Experiment, *, validated_variant_keys: list[str]) -> dict[str, Any]:
        """The snapshot that a launch stores, read from the flag row under a lock. A flag write takes
        the same lock, so the snapshot is the rule as it is when the experiment starts.

        The launch validated the baseline and the excluded variants against `validated_variant_keys`
        before it took the lock. A rule that holds other variants by now fails the launch, so that the
        stored snapshot is the rule those checks passed on.
        """
        feature_flag = (
            FeatureFlag.objects.select_for_update()
            .filter(pk=experiment.feature_flag_id, team_id=experiment.team_id)
            .first()
        )
        if feature_flag is None:
            raise ValidationError("Experiment cannot be launched because its feature flag has been deleted.")
        try:
            snapshot = build_rule_snapshot(feature_flag, experiment.feature_flag_rule_id)
            locked_variant_keys = cls._variant_keys(experiment_rule_from_snapshot(snapshot).variants)
        except (ExperimentRuleError, ConfigFormatError) as error:
            raise ValidationError(f"This experiment's feature flag rule can't be read: {error}") from error
        if locked_variant_keys != validated_variant_keys:
            raise ValidationError(
                "The variants of this experiment's feature flag rule changed during the launch. "
                "Launch the experiment again."
            )
        return snapshot

    @staticmethod
    def _assign_uuids_to_metrics(
        metrics: list[dict] | None,
        *,
        seen: set[str] | None = None,
    ) -> list[dict] | None:
        """Return a deep copy of ``metrics`` with a unique ``uuid`` on every entry.

        Fills missing uuids and regenerates any uuid that collides with one already
        in ``seen`` (used to share a single uniqueness space across primary +
        secondary metric lists, plus saved-metric query uuids).

        Ordering arrays need no remap from this function: the first occurrence of a
        duplicated uuid keeps its original value, so existing ordering entries stay
        valid, and a regenerated duplicate ranks last until someone reorders.

        Callers pass dicts by reference, so we deepcopy to avoid leaking the
        generated uuid back into their data.
        """
        if metrics is None:
            return None
        prepared = deepcopy(metrics)
        seen = seen if seen is not None else set()
        for metric in prepared:
            original = metric.get("uuid")
            if not original or original in seen:
                new_uuid = str(uuid4())
                metric["uuid"] = new_uuid
                seen.add(new_uuid)
            else:
                seen.add(original)
        return prepared

    @staticmethod
    def _remap_ordering(ordering: list[str] | None, remap: dict[str, str]) -> list[str] | None:
        """Rewrite an ordering array with the old→new uuid mapping from dedup."""
        if not ordering or not remap:
            return ordering
        return [remap.get(uuid, uuid) for uuid in ordering]

    def _collect_saved_metric_uuids(self, saved_metrics_ids: list | None) -> set[str]:
        """Return the set of saved-metric query uuids referenced by ``saved_metrics_ids``.

        These uuids live in the experiment's ordering arrays alongside inline-metric
        uuids. Any inline metric in the same write must not collide with one — if
        the payload reuses a saved-metric uuid for an inline metric, dedup
        regenerates the inline copy so each ordering entry resolves to one thing.
        """
        if not saved_metrics_ids:
            return set()
        ids = [sm["id"] for sm in saved_metrics_ids if isinstance(sm, dict) and "id" in sm]
        if not ids:
            return set()
        seen: set[str] = set()
        for sm in ExperimentSavedMetric.objects.filter(id__in=ids, team_id=self.team.id).only("query"):
            if sm.query and (uuid := sm.query.get("uuid")):
                seen.add(uuid)
        return seen

    @staticmethod
    def _linked_saved_metric_queries(experiment: Experiment) -> list[dict]:
        return [
            link.saved_metric.query
            for link in experiment.experimenttosavedmetric_set.select_related("saved_metric")
            if link.saved_metric.query
        ]

    def _enforce_changed_metrics_compile(
        self, experiment: Experiment, update_data: dict, saved_metric_links: list[dict] | None
    ) -> dict[str, Any]:
        """Compile the metrics that the update changes, and return the query of each shared metric it links, by id."""
        stored_metrics = get_effective_experiment_metrics(experiment)
        previous = [metric.definition for metric in stored_metrics]
        current = [
            metric
            for field in ("metrics", "metrics_secondary")
            for metric in (update_data.get(field, getattr(experiment, field)) or [])
            if isinstance(metric, dict)
        ]
        queries: dict[str, Any] = {}
        if saved_metric_links is None:
            current += [metric.definition for metric in stored_metrics if metric.source == "saved"]
        else:
            # The API accepts an id as a string, so the ids are compared as strings.
            queries = {
                str(saved_metric.id): saved_metric.query
                for saved_metric in ExperimentSavedMetric.objects.filter(
                    id__in=[link["id"] for link in saved_metric_links], team_id=self.team.id
                ).only("query")
            }
            for link in saved_metric_links:
                if str(link["id"]) not in queries:
                    raise ValidationError("Saved metric does not exist or does not belong to this project")
                if queries[str(link["id"])]:
                    current.append(apply_saved_metric_overrides(queries[str(link["id"])], link.get("metadata")))
        exposure_changed = (
            "exposure_criteria" in update_data and update_data["exposure_criteria"] != experiment.exposure_criteria
        )
        changed = changed_metric_definitions(previous, current, exposure_changed=exposure_changed)
        if changed or exposure_changed:
            candidate = copy(experiment)
            for attr, value in update_data.items():
                setattr(candidate, attr, value)
            compiler = metric_compiler_for(candidate, user=self.user)
            if not enforce_metrics_compile(compiler, changed) and exposure_changed:
                enforce_exposure_compile(compiler)
        return queries

    def _lock_saved_metrics(self, saved_metric_ids: list[Any]) -> dict[str, Any]:
        return {
            str(saved_metric.id): saved_metric.query
            for saved_metric in ExperimentSavedMetric.objects.select_for_update()
            .filter(id__in=saved_metric_ids, team_id=self.team.id)
            .only("query")
        }

    def _lock_compiled_saved_metric_queries(self, compiled_queries: dict[str, Any]) -> None:
        """Refuse the update when a shared metric it links changed after the compile, because the new query was
        never compiled for this experiment. The lock makes a later shared metric edit wait and see the new links."""
        if self._lock_saved_metrics(list(compiled_queries)) != compiled_queries:
            raise ValidationError("A shared metric changed while this experiment was saved. Save again.")

    def _collect_saved_metric_queries(self, saved_metrics_ids: list | None) -> list[dict]:
        """Query definitions of the attached saved metrics, so their tables get the same warehouse
        access check as inline metrics."""
        if not saved_metrics_ids:
            return []
        ids = [sm["id"] for sm in saved_metrics_ids if isinstance(sm, dict) and "id" in sm]
        if not ids:
            return []
        return [
            sm.query
            for sm in ExperimentSavedMetric.objects.filter(id__in=ids, team_id=self.team.id).only("query")
            if sm.query
        ]

    @staticmethod
    def _regenerate_all_metric_uuids(metrics: list[dict] | None) -> tuple[list[dict] | None, dict[str, str]]:
        """Return a deep copy of ``metrics`` with every uuid regenerated.

        Used by clone flows so a cloned experiment never shares metric uuids with
        its source. Returns the prepared list plus an old→new mapping the caller
        threads into the corresponding ordering array.
        """
        if metrics is None:
            return None, {}
        prepared = deepcopy(metrics)
        remap: dict[str, str] = {}
        for metric in prepared:
            new_uuid = str(uuid4())
            original = metric.get("uuid")
            if original:
                remap[original] = new_uuid
            metric["uuid"] = new_uuid
        return prepared, remap

    def _get_team_experiments_config(self) -> TeamExperimentsConfig:
        return get_or_create_team_extension(self.team, TeamExperimentsConfig)

    @staticmethod
    def _with_default_effect(
        running_time_calculation: dict, parameters: dict | None, team_config: TeamExperimentsConfig
    ) -> dict:
        if running_time_calculation.get("minimum_detectable_effect") is not None:
            return running_time_calculation
        # The effect from `parameters` wins over the team default, which the target would otherwise read first.
        effect = valid_minimum_detectable_effect((parameters or {}).get("minimum_detectable_effect"))
        if effect is None:
            effect = team_config.default_minimum_detectable_effect
        if effect is None:
            return running_time_calculation
        return {**running_time_calculation, "minimum_detectable_effect": effect}

    def _apply_stats_config_defaults(
        self, stats_config: dict | None, team_config: TeamExperimentsConfig | None = None
    ) -> dict:
        """Apply team-level defaults to stats_config."""
        result = dict(stats_config or {})
        config = team_config or self._get_team_experiments_config()

        if not result.get("method"):
            default_method = config.default_experiment_stats_method or "bayesian"
            result["method"] = default_method

        if config.default_experiment_confidence_level is not None:
            confidence_level = float(config.default_experiment_confidence_level)
            bayesian_config = result.get("bayesian") or {}
            frequentist_config = result.get("frequentist") or {}
            if bayesian_config.get("ci_level") is None:
                result["bayesian"] = {**bayesian_config, "ci_level": confidence_level}
            if frequentist_config.get("alpha") is None:
                result["frequentist"] = {**frequentist_config, "alpha": 1 - confidence_level}

        return result

    def _apply_exposure_criteria_defaults(self, exposure_criteria: dict | None) -> dict:
        """Apply default exposure criteria if not provided."""
        return apply_exposure_criteria_defaults(exposure_criteria)

    def _apply_web_variants(self, experiment: Experiment, variants: list[dict]) -> None:
        """Copy variant rollout data to web experiment."""
        web_variants = {}
        for variant in variants:
            web_variants[variant.get("key")] = {
                "rollout_percentage": variant.get("rollout_percentage"),
            }
        experiment.variants = web_variants
        self._bump_version_and_save(experiment, update_fields=["variants"])

    def _sync_saved_metrics(
        self,
        experiment: Experiment,
        saved_metrics_ids: list[dict],
        serializer_context: dict | None,
    ) -> None:
        """Create saved metric junction records."""
        context = serializer_context or self._build_serializer_context()

        for saved_metric_data in saved_metrics_ids:
            _create_saved_metric_link(
                experiment_id=experiment.id,
                saved_metric_id=saved_metric_data["id"],
                metadata=saved_metric_data.get("metadata"),
                context=context,
            )

    # ------------------------------------------------------------------
    # Launch
    # ------------------------------------------------------------------

    # Not @transaction.atomic: the flag flip goes through the FeatureFlagSerializer
    # approval workflow, which conflicts with atomic (an ApprovalRequired propagating
    # out of an atomic block would roll back the just-created ChangeRequest). The flag
    # is flipped through the gate first, so an ApprovalRequired aborts before any
    # experiment mutation.
    def assert_user_may_run_warehouse_native_sources(self, experiment: Experiment) -> None:
        """A launch and a manual recalculation send the experiment's sources to the customer's warehouse with no
        user to check. So the acting user needs the access a save needs, even when the sources are unchanged."""
        validate_experiment_warehouse_native_sources(
            exposure_criteria=experiment.exposure_criteria,
            metrics=[
                *(experiment.metrics or []),
                *(experiment.metrics_secondary or []),
                *self._linked_saved_metric_queries(experiment),
            ],
            team=self.team,
            user=self.user,
        )

    def launch_experiment(self, experiment: Experiment, *, request: Any | None = None) -> Experiment:
        """Launch a draft experiment: validate readiness, set start_date, activate feature flag.

        A rule-linked experiment does not touch its flag. Its launch stores the snapshot of its rule,
        which its results read from then on.
        """
        if not experiment.is_draft:
            raise ValidationError("Experiment has already been launched.")
        self.assert_user_may_run_warehouse_native_sources(experiment)
        self.reject_deleted_cohorts(experiment, action="launching")

        # Validate feature flag configuration
        feature_flag = experiment.feature_flag
        self._assert_flag_access(feature_flag)
        if experiment.is_rule_linked:
            self._validate_rule_for_launch(experiment, feature_flag)
        else:
            self._validate_flag_for_launch(experiment, feature_flag)

        # The flag may have lost 'control' since create (out-of-band edit), so pin the
        # inferred baseline before it goes live — the fingerprints below and all later
        # results must not depend on variant order. A dangling configured baseline is
        # rejected rather than silently launched with uncomputable results.
        flag_variant_keys = self._variant_keys(self._flag_variants(experiment))
        self.validate_stats_config(experiment.stats_config, flag_variant_keys)
        experiment.stats_config = self._materialize_baseline_variant_key(experiment.stats_config, flag_variant_keys)
        if experiment.excluded_variants:
            self._validate_excluded_variant_keys(
                experiment.excluded_variants,
                flag_variant_keys,
                get_baseline_variant_key(experiment.stats_config, flag_variant_keys),
            )

        # Activate the feature flag through the approval gate first. If approval is
        # required this raises ApprovalRequired (-> 409) before we touch the experiment,
        # so start_date stays None and the experiment is not launched.
        # A rule-linked experiment is one rule of a flag that can serve others, so its launch leaves
        # the flag as it is. Turning that flag on stays a flag write, with the flag's own review.
        if not experiment.is_rule_linked:
            set_flag_active(feature_flag, True, team=self.team, user=self.user, request=request)

        # Set start_date and persist under the experiment row lock. Refresh the metric
        # collections from the locked row first so fingerprints recompute against the current
        # metrics and the launch save can't revert a metric edit another writer committed
        # since this request loaded the experiment.
        update_fields = ["start_date", "stats_config", "metrics", "metrics_secondary", "version", "updated_at"]
        with transaction.atomic():
            locked_version = (
                Experiment.objects.select_for_update()
                .filter(pk=experiment.pk)
                .values_list("version", flat=True)
                .first()
                or 0
            )
            experiment.refresh_from_db(fields=["metrics", "metrics_secondary"])
            if experiment.is_rule_linked:
                # A launch that lost a race to another one must not replace the snapshot the first stored.
                if Experiment.objects.filter(pk=experiment.pk, start_date__isnull=False).exists():
                    raise ValidationError("Experiment has already been launched.")
                # Before the start date, so that the fingerprints below read the snapshot too.
                experiment.feature_flag_rule_snapshot = self._locked_rule_snapshot(
                    experiment, validated_variant_keys=flag_variant_keys
                )
                update_fields.append("feature_flag_rule_snapshot")
            experiment.start_date = timezone.now()

            # Recompute metric fingerprints with the new start_date
            calculation_settings = ExperimentCalculationSettings.from_experiment(experiment)
            for metric_field, role in _INLINE_METRIC_FIELD_ROLES:
                metrics = getattr(experiment, metric_field, None)
                if metrics:
                    setattr(experiment, metric_field, stamp_calculation_keys(metrics, role, calculation_settings))

            experiment.version = locked_version + 1
            # stats_config carries the baseline-variant pin materialized above; persist it too.
            experiment.save(update_fields=update_fields)

        self._report_experiment_launched(experiment, launch_path="launch_endpoint", request=request)
        self._notify_experiment_launched(experiment)

        return experiment

    # ------------------------------------------------------------------
    # Archive
    # ------------------------------------------------------------------

    @transaction.atomic
    def archive_experiment(
        self,
        experiment: Experiment,
        *,
        disable_feature_flag: bool = False,
        can_write_feature_flag: bool = True,
        request: Any | None = None,
    ) -> Experiment:
        """Archive an ended experiment: validate it has ended, set archived=True.

        When the linked flag is still enabled, it is only disabled and archived if
        ``disable_feature_flag`` is set — an enabled flag may still be serving traffic
        (e.g. rolling out the winning variant), so archiving it is an explicit choice.
        An already-disabled flag is archived regardless.

        ``can_write_feature_flag`` reflects whether the caller's token carries
        ``feature_flag:write`` — touching the linked flag is skipped when it doesn't.
        """
        if experiment.archived:
            raise ValidationError("Experiment is already archived.")
        if not experiment.is_stopped:
            raise ValidationError("Experiment must be ended before it can be archived.")
        if disable_feature_flag:
            self._reject_rule_linked(
                experiment, "disabling its feature flag with the archive", instead="Disable the feature flag itself."
            )

        experiment.archived = True
        self._bump_version_and_save(experiment, update_fields=["archived"])

        self._archive_linked_feature_flag(
            experiment,
            disable_if_active=disable_feature_flag,
            can_write_feature_flag=can_write_feature_flag,
            request=request,
        )

        self._report_lifecycle_event(experiment, "experiment archived", request=request)

        return experiment

    def _archive_linked_feature_flag(
        self,
        experiment: Experiment,
        *,
        disable_if_active: bool = False,
        can_write_feature_flag: bool = True,
        request: Any | None = None,
    ) -> None:
        """Archive the experiment's flag along with it, so it stops cluttering the flag list.

        An already-disabled flag is archived. An enabled flag is left untouched unless
        ``disable_if_active`` is set, in which case it is disabled and archived together —
        an enabled flag may still be serving traffic (e.g. rolling out the winning variant).
        Never touches a flag still used by another live experiment.

        Mutating the linked flag is gated by the same authorization the flag API enforces:
        the caller's token must carry ``feature_flag:write`` (``can_write_feature_flag``)
        and the user must have editor access to the flag, and disabling an active flag is
        refused when an approval policy would gate it (a side-effect mutation can't be
        routed through the change-request flow). The implicit archive-only cleanup is
        skipped silently when the caller lacks access — the experiment still archives.
        """
        # A rule-linked experiment is one rule of its flag, so the flag does not follow its archive.
        if experiment.is_rule_linked:
            return
        # Lock the row so a concurrent enable can't slip in between the check and the save,
        # which would produce an archived flag that is still active.
        feature_flag = (
            FeatureFlag.objects.select_for_update()
            .filter(pk=experiment.feature_flag_id, team_id=experiment.team_id)
            .first()
        )
        if feature_flag is None or feature_flag.deleted or feature_flag.archived:
            return
        if feature_flag.experiment_set.not_deleted().filter(archived=False).exclude(id=experiment.id).exists():
            return

        can_edit = user_can_edit_flag(feature_flag, team=self.team, user=self.user)

        if feature_flag.active:
            if not disable_if_active:
                return
            # Explicit, user-requested flag change: enforce the same gates the flag API does.
            if not can_write_feature_flag:
                raise PermissionDenied(
                    "You don't have feature flag write access, so this experiment's feature flag can't be disabled."
                )
            if not can_edit:
                raise PermissionDenied(
                    "You don't have editor access to this experiment's feature flag, so it can't be disabled. "
                    "Archive the experiment without disabling the flag, or ask someone with flag access."
                )
            # A side-effect mutation can't be routed through the change-request flow (this runs
            # inside archive_experiment's transaction, so an ApprovalRequired would roll back the
            # just-created ChangeRequest) — refuse up front instead of letting the gate fire.
            if flag_disable_requires_approval(feature_flag.id, team=self.team):
                raise PermissionDenied(
                    "Disabling this feature flag requires approval. Disable it from the feature flag page "
                    "to go through the approval flow, then archive the experiment."
                )
        elif not can_edit or not can_write_feature_flag:
            # Implicit cleanup of an already-disabled flag — skip silently when the caller
            # lacks flag editor access or feature_flag:write scope; the experiment still archives.
            return

        # Gated write: disabling applies the flag API's dependents guard
        # (raise_if_flag_has_dependents) inside the serializer.
        archive_flag(
            feature_flag,
            team=self.team,
            user=self.user,
            request=request,
            disable_if_active=disable_if_active,
        )

        # Sync the cached relation so the serialized response reflects the flag we just
        # mutated — experiment.feature_flag is a separately-loaded instance otherwise.
        experiment.feature_flag = feature_flag

        # Remember that this experiment archived the flag, so unarchiving the experiment
        # only undoes its own archive — never one the user performed manually.
        experiment.feature_flag_auto_archived = True
        experiment.save(update_fields=["feature_flag_auto_archived"])

    # ------------------------------------------------------------------
    # Unarchive
    # ------------------------------------------------------------------

    @transaction.atomic
    def unarchive_experiment(
        self, experiment: Experiment, *, can_write_feature_flag: bool = True, request: Any | None = None
    ) -> Experiment:
        """Unarchive an archived experiment: validate it is archived, set archived=False.

        ``can_write_feature_flag`` reflects whether the caller's token carries
        ``feature_flag:write`` — un-archiving the linked flag is skipped when it doesn't.
        """
        if not experiment.archived:
            raise ValidationError("Experiment is not archived.")
        self.reject_deleted_cohorts(experiment, action="unarchiving")

        experiment.archived = False
        self._bump_version_and_save(experiment, update_fields=["archived"])

        self._unarchive_linked_feature_flag(experiment, can_write_feature_flag=can_write_feature_flag, request=request)

        self._report_lifecycle_event(experiment, "experiment unarchived", request=request)

        return experiment

    def reject_deleted_cohorts(
        self,
        experiment: Experiment,
        *,
        action: str,
        update_data: dict | None = None,
        saved_metric_ids: Iterable[int] | None = None,
    ) -> None:
        """Refuse to launch, unarchive or restore an experiment that filters on a deleted or missing cohort.

        HogQL rejects such a cohort, so the exposure query and every metric of the experiment would fail. The cohort
        delete guard skips archived and deleted experiments, so their cohorts can be deleted in the meantime.
        ``update_data`` and ``saved_metric_ids`` give the values a PATCH is about to write.
        """
        update_data = update_data or {}
        saved_metrics = (
            ExperimentSavedMetric.objects.filter(id__in=saved_metric_ids, team_id=self.team.id)
            if saved_metric_ids is not None
            else experiment.saved_metrics.all()
        )
        ids = cohort_ids(
            [
                *(
                    update_data.get(field, getattr(experiment, field))
                    for field in ("exposure_criteria", "metrics", "metrics_secondary")
                ),
                *saved_metrics.values_list("query", flat=True),
            ]
        )
        if not ids:
            return
        live_ids = set(
            Cohort.objects.filter(team__project_id=self.team.project_id, pk__in=ids, deleted=False).values_list(
                "pk", flat=True
            )
        )
        # The error names IDs only, because the caller may not be allowed to read these cohorts.
        if gone := sorted(ids - live_ids):
            raise ValidationError(
                f"This experiment filters on deleted or missing cohorts: ID {', '.join(map(str, gone))}. Restore "
                f"them, or remove them from the exposure criteria and metrics, before {action} the experiment."
            )

    def _unarchive_linked_feature_flag(
        self, experiment: Experiment, *, can_write_feature_flag: bool = True, request: Any | None = None
    ) -> None:
        """Mirror of _archive_linked_feature_flag: bring the flag back with the experiment.

        Only undoes an archive this experiment performed — a flag the user archived
        manually stays archived. The flag stays disabled either way; re-enabling it is
        an explicit user decision. Un-archiving the flag is a feature_flag write, so it's
        skipped (leaving the flag archived and the bookkeeping intact, recoverable later)
        when the caller lacks feature_flag:write scope or editor access to the flag. The flag
        also stays archived when one of its release conditions targets a deleted cohort.
        """
        if not experiment.feature_flag_auto_archived:
            return

        feature_flag = (
            FeatureFlag.objects.select_for_update()
            .filter(pk=experiment.feature_flag_id, team_id=experiment.team_id)
            .first()
        )
        if feature_flag is None or feature_flag.deleted or not feature_flag.archived:
            # Flag is gone or already un-archived — clear the now-stale bookkeeping.
            experiment.feature_flag_auto_archived = False
            experiment.save(update_fields=["feature_flag_auto_archived"])
            return

        if not can_write_feature_flag or not user_can_edit_flag(feature_flag, team=self.team, user=self.user):
            return

        try:
            validate_flag_restorable(feature_flag.id, team_id=feature_flag.team_id, user=self.user)
        except ValidationError:
            logger.warning(
                "experiment_flag_unarchive_skipped",
                experiment_id=experiment.pk,
                flag_id=feature_flag.pk,
                team_id=self.team.pk,
                reason="flag_targets_missing_or_deleted_cohort",
            )
            return

        # Gated write inside unarchive_experiment's transaction: safe because an
        # archived-only payload matches no approval action (enable/disable detect on
        # `active`, update on `filters`), so the gate can't raise ApprovalRequired here
        # and roll back a just-created change request.
        unarchive_flag(feature_flag, team=self.team, user=self.user, request=request)

        experiment.feature_flag_auto_archived = False
        experiment.save(update_fields=["feature_flag_auto_archived"])

    # ------------------------------------------------------------------
    # Pause / Resume
    # ------------------------------------------------------------------

    # Not @transaction.atomic — the flag flip goes through the FeatureFlagSerializer
    # approval workflow, which conflicts with atomic (see the flag facade's set_flag_active).
    def pause_experiment(self, experiment: Experiment, *, request: Any | None = None) -> Experiment:
        """Pause a running experiment: deactivate its feature flag so it is no longer served by /decide."""
        if experiment.is_draft:
            raise ValidationError("Experiment has not been launched yet.")
        if experiment.is_stopped:
            raise ValidationError("Experiment has already ended.")
        self._reject_rule_linked(experiment, "pausing", instead="Pause the rule on the feature flag instead.")

        feature_flag = experiment.feature_flag
        if feature_flag is None:
            raise ValidationError("Experiment does not have a feature flag linked.")
        if not feature_flag.active:
            raise ValidationError("Experiment is already paused.")
        self._assert_flag_access(feature_flag)

        # Deactivate through the approval gate. An ApprovalRequired (-> 409) aborts the
        # pause before we report it, leaving the flag active.
        set_flag_active(feature_flag, False, team=self.team, user=self.user, request=request)

        # Re-fetch so the serializer sees the updated flag
        experiment.feature_flag = feature_flag

        # The flag flip logs under the FeatureFlag scope only; without this entry the
        # experiment's History tab shows nothing for the pause.
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self.user,
            was_impersonated=is_impersonated_session(request) if request else False,
            item_id=experiment.pk,
            scope="Experiment",
            activity="paused",
            detail=Detail(name=experiment.name),
        )

        self._report_lifecycle_event(experiment, "experiment paused", request=request)

        return experiment

    # Not @transaction.atomic — the flag flip goes through the FeatureFlagSerializer
    # approval workflow, which conflicts with atomic (see the flag facade's set_flag_active).
    def resume_experiment(self, experiment: Experiment, *, request: Any | None = None) -> Experiment:
        """Resume a paused experiment: reactivate its feature flag so /decide serves variants again."""
        if experiment.is_draft:
            raise ValidationError("Experiment has not been launched yet.")
        if experiment.is_stopped:
            raise ValidationError("Experiment has already ended.")
        self._reject_rule_linked(
            experiment, "resuming", instead="Turn the feature flag on, or resume the rule on the feature flag."
        )

        feature_flag = experiment.feature_flag
        if feature_flag is None:
            raise ValidationError("Experiment does not have a feature flag linked.")
        if feature_flag.active:
            raise ValidationError("Experiment is not paused.")
        self._assert_flag_access(feature_flag)

        # Reactivate through the approval gate. An ApprovalRequired (-> 409) aborts the
        # resume before we report it, leaving the flag paused.
        set_flag_active(feature_flag, True, team=self.team, user=self.user, request=request)

        # Re-fetch so the serializer sees the updated flag
        experiment.feature_flag = feature_flag

        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self.user,
            was_impersonated=is_impersonated_session(request) if request else False,
            item_id=experiment.pk,
            scope="Experiment",
            activity="resumed",
            detail=Detail(name=experiment.name),
        )

        self._report_lifecycle_event(experiment, "experiment resumed", request=request)

        return experiment

    # ------------------------------------------------------------------
    # Freeze exposure
    # ------------------------------------------------------------------

    # Not wrapped in @transaction.atomic at the method level: building the snapshot cohort writes to
    # ClickHouse and Postgres (non-transactional side effects), so rather than rely on rollback we
    # clean up the cohort by hand if the locked phase below fails.
    def freeze_exposure(self, experiment: Experiment, *, request: Any) -> Experiment:
        """Freeze exposure on a running experiment while metrics keep flowing.

        Moves the experiment into an "exposure frozen" state: it snapshots the
        already-exposed users into a static cohort and narrows every flag release
        group to that cohort, so new users can no longer enter the experiment while
        already-enrolled users keep their deterministically-assigned variant
        (``multivariate.variants`` is left untouched). Unlike ``end_experiment``,
        ``end_date`` stays null so long-term metrics (revenue/LTV/renewals/retention)
        keep accumulating — the whole point of freezing exposure.

        The snapshot is built synchronously, *before* the flag is narrowed, so the
        flag never points at an unpopulated cohort (which would briefly match no
        one). To keep the request bounded, the exposed-set scan is capped at
        FREEZE_EXPOSURE_QUERY_TIMEOUT_SECONDS and FREEZE_EXPOSURE_MAX_EXPOSED_USERS;
        experiments exceeding either bound — long-running, very-high-traffic ones —
        are rejected rather than frozen in-request.

        Group-aggregated experiments are rejected: their flags target groups, not
        persons, so a person cohort cannot freeze the exposed set. Experiments whose
        exposed set contains a material share of anonymous (personless) users are
        rejected too, since cohort membership is person-keyed and freezing would drop
        those users' variants (see _resolve_exposed_persons).

        Runs in two phases because the snapshot build can take tens of seconds — plenty of
        time for a concurrent freeze, pause, end, or flag edit to land. Phase 1 (unlocked)
        runs the guards to fail fast, then the expensive ClickHouse scan and cohort build.
        Phase 2 re-fetches the flag under ``select_for_update``, re-runs every guard against
        the fresh rows, and computes the narrowed filters from the fresh state — so a losing
        concurrent freeze gets "already frozen" (and deletes its own cohort) instead of
        double-freezing, and a flag edit that landed mid-scan is narrowed rather than
        clobbered with pre-scan filters.

        ``request`` is required because FeatureFlagSerializer needs a real request
        with authentication and session context to persist the flag change.
        """
        # Phase timings are logged at the end: the freeze spans several backends (ClickHouse scan,
        # personhog RPCs, cohort build with its cache side effects, flag save) whose relative cost
        # can't be reconstructed from any single backend's logs — see experiment_freeze_exposure_timing.
        freeze_started_at = time.monotonic()

        # Phase 1 — unlocked: fail obviously-invalid requests before the expensive snapshot build.
        # The access check runs first so a caller who may not narrow the flag never pays for the
        # scan, and never leaves a snapshot cohort behind.
        self._assert_flag_access(experiment.feature_flag)
        self._validate_freeze_exposure_state(experiment)
        # Separate checkpoint so scan_ms measures only the ClickHouse scan — the guard above can
        # lazy-load the flag row, and folding that into scan_ms would misattribute it.
        scan_started_at = time.monotonic()

        # 1. Snapshot the actually-exposed set (bounded by time + count; raises if too large to freeze in-request).
        exposed_person_uuids = self._fetch_exposed_person_uuids(experiment)
        scan_done_at = time.monotonic()
        if not exposed_person_uuids:
            # An empty snapshot cohort ANDed into every release group would un-enroll every user.
            raise ValidationError(
                "No users have been exposed to this experiment yet, so freezing would stop it for everyone. "
                "Wait until the experiment has recorded exposures."
            )

        # 2. Resolve the exposed set to person ids, failing closed if a material share has no
        # person profile: cohort membership is person-keyed, so those users would silently lose
        # their variant. The resolved pairs feed the snapshot insert directly, so the persons
        # aren't fetched from personhog a second time.
        resolved_person_pairs = self._resolve_exposed_persons(exposed_person_uuids)
        resolve_done_at = time.monotonic()

        # 3. Materialize it into a static cohort synchronously, so the flag never points at an unpopulated cohort.
        exposure_snapshot = self._create_exposure_snapshot_cohort(experiment, resolved_person_pairs)
        cohort_build_done_at = time.monotonic()

        # Phase 2 — locked: any failure here drops the snapshot cohort, which is referenced only by
        # the flag change attempted below — a failed freeze should leave nothing behind.
        try:
            with transaction.atomic():
                # Lock the flag row so the guard re-check, the transform, and the save happen against
                # a state no concurrent freeze/pause/archive/reset/edit can move underneath us — those
                # writers either committed (we see them) or block until we commit (reset takes this
                # same lock in _clear_frozen_exposure, so it can't slip between our re-check and save).
                locked_flag = (
                    FeatureFlag.objects.select_for_update()
                    .filter(pk=experiment.feature_flag_id, team_id=experiment.team_id)
                    .first()
                )
                if locked_flag is None:
                    raise ValidationError("Experiment's feature flag has been deleted.")
                experiment.refresh_from_db()
                # refresh_from_db keeps the cached relation when the FK id is unchanged — swap in the
                # locked row explicitly so the guards read the fresh flag state.
                experiment.feature_flag = locked_flag
                self._validate_freeze_exposure_state(experiment)

                # 4. Narrow every release group to that cohort and stamp the marker.
                #
                # Design note (local evaluation): the narrowed flag now references a static cohort, whose
                # per-person membership can't be shipped to SDKs that evaluate flags locally — static cohorts
                # are excluded from the local-eval flag definitions (products/feature_flags/backend/local_evaluation.py).
                # Such SDKs can't resolve the cohort, so they treat the flag as inconclusive and fall back to
                # /decide, where the freeze is applied correctly; under only_evaluate_locally=True they instead
                # return the flag's default for everyone. This is the standard behavior of any static-cohort flag,
                # not specific to freezing — it just means a frozen experiment is evaluated server-side via /decide
                # rather than locally.
                new_filters = _restrict_filters_to_frozen_cohort(locked_flag.filters, exposure_snapshot.id)

                # 5. Persist the narrowed filters via the gated flag write.
                #
                # Design note (approvals): FeatureFlagSerializer.update is decorated with @approval_gate.
                # The `feature_flag.update` policy gates release condition changes on standalone flags
                # only. An experiment owns this flag, so only `active` and `rollout_percentage` changes
                # are gated here (see UpdateFeatureFlagAction in
                # products/approvals/backend/actions/feature_flags.py).
                # Freezing exposure only AND-s a cohort condition into each group's `properties` and stamps
                # `description`; it changes neither `active` nor `rollout_percentage`, so the gate never
                # matches and no change request is raised. We therefore don't special-case ApprovalRequired
                # here. If approvals ever gate property/cohort changes on experiment flags, revisit this: the
                # snapshot cohort would then need to outlive a pending change request rather than be cleaned up below.
                # Mark the write as freeze-driven so the flag's log entry does not read as
                # a manual targeting edit.
                locked_flag._activity_trigger = self._exposure_freeze_trigger(experiment, frozen=True)
                update_flag(
                    locked_flag,
                    {"filters": new_filters},
                    team=self.team,
                    user=self.user,
                    request=request,
                )
        except Exception:
            exposure_snapshot.delete()
            raise

        # Refresh so the experiment's nested flag reflects the narrowed filters when serialized.
        locked_flag.refresh_from_db()
        experiment.feature_flag = locked_flag
        flag_save_done_at = time.monotonic()

        # end_date intentionally left null — metrics keep flowing.

        # The flag write above logs under the FeatureFlag scope only; without this entry the
        # experiment's History tab shows nothing for the freeze.
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self.user,
            was_impersonated=is_impersonated_session(request),
            item_id=experiment.pk,
            scope="Experiment",
            activity="exposure_frozen",
            detail=Detail(name=experiment.name),
        )

        self._report_lifecycle_event(experiment, "experiment exposure frozen", request=request)

        # flag_save_ms includes the transaction commit, so it carries the on-commit flag cache
        # rebuilds; cohort_build_ms carries the cohort dependency cache warm-up triggered by the
        # snapshot cohort's creation.
        logger.info(
            "experiment_freeze_exposure_timing",
            team_id=self.team.pk,
            experiment_id=experiment.pk,
            exposed_count=len(exposed_person_uuids),
            scan_ms=round((scan_done_at - scan_started_at) * 1000),
            resolve_ms=round((resolve_done_at - scan_done_at) * 1000),
            cohort_build_ms=round((cohort_build_done_at - resolve_done_at) * 1000),
            flag_save_ms=round((flag_save_done_at - cohort_build_done_at) * 1000),
            total_ms=round((time.monotonic() - freeze_started_at) * 1000),
        )

        return experiment

    def _validate_freeze_exposure_state(self, experiment: Experiment) -> None:
        """Guards for freeze_exposure, run twice: unlocked before the expensive snapshot build to
        fail fast, and again under the flag lock to fail closed against whatever landed mid-build.
        The preconditions live on the model (Experiment.freeze_exposure_blocker) so the serializer's
        can_freeze_exposure gate and this validator can't drift apart."""
        blocker = experiment.freeze_exposure_blocker
        if blocker is not None:
            raise ValidationError(_FREEZE_EXPOSURE_BLOCKER_MESSAGES[blocker])

    def _fetch_exposed_person_uuids(self, experiment: Experiment) -> list[str]:
        """Return the UUIDs of persons already exposed to the experiment, bounded by time and count.

        Runs a synchronous scan of the experiment's exposure events, honoring
        ``exposure_criteria`` (custom exposure event or action plus its property filters) and the
        resolved default exposure event via the same helpers the metrics pipeline uses,
        and requiring the exposure to have landed a variant — so the snapshot is the analyzed
        population, not everyone who fired the event.
        Capped at FREEZE_EXPOSURE_QUERY_TIMEOUT_SECONDS and returning at most
        FREEZE_EXPOSURE_MAX_EXPOSED_USERS + 1 rows so an over-cap set can be detected and rejected.

        Deliberate deviation from the analysis-side definition:
        ``exposure_criteria.filterTestAccounts`` is NOT applied. It shapes which exposures are
        *analyzed*; this snapshot decides who keeps being *served* a variant, and excluding test
        accounts from it would evict the team's own users at freeze time.
        """
        # start_date is guaranteed non-null here — the caller already asserted the experiment is running.
        start_date = experiment.start_date
        assert start_date is not None
        flag_key = experiment.get_feature_flag_key()

        # The same rollout resolution the analysis queries apply: a post-cutoff experiment frozen
        # off $feature_flag_called would snapshot nobody once the two events stop being emitted
        # together, and an empty snapshot un-enrolls everyone.
        default_exposure_event = resolve_default_exposure_event(start_date)
        _, variant_property = get_exposure_event_and_property(
            flag_key, experiment.exposure_criteria, default_exposure_event=default_exposure_event
        )
        variant_keys = [variant["key"] for variant in experiment.feature_flag.variants]

        conditions: list[ast.Expr] = [
            ast.CompareOperation(
                op=ast.CompareOperationOp.GtEq,
                left=ast.Field(chain=["timestamp"]),
                right=ast.Constant(value=start_date),
            ),
            *build_exposure_event_conditions(
                experiment.exposure_criteria, self.team, flag_key, default_exposure_event=default_exposure_event
            ),
        ]
        if variant_keys:
            conditions.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["properties", variant_property]),
                    right=ast.Constant(value=variant_keys),
                )
            )

        query = ast.SelectQuery(
            select=[ast.Field(chain=["person_id"])],
            distinct=True,
            select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
            where=ast.And(exprs=conditions),
            limit=ast.Constant(value=FREEZE_EXPOSURE_MAX_EXPOSED_USERS + 1),
        )
        try:
            with tags_context(
                product=Product.EXPERIMENTS,
                feature=Feature.COHORT,
                team_id=self.team.pk,
                org_id=self.team.organization_id,
            ):
                response = execute_hogql_query(
                    query,
                    team=self.team,
                    settings=HogQLGlobalSettings(max_execution_time=FREEZE_EXPOSURE_QUERY_TIMEOUT_SECONDS),
                    # Under the default LimitContext.QUERY the printer clamps any top-level LIMIT to
                    # MAX_SELECT_RETURNED_ROWS (50k), which would silently truncate the snapshot and
                    # keep the over-cap guard below from ever firing. COHORT_CALCULATION disables the
                    # clamp so our explicit LIMIT (cap + 1) is what actually runs.
                    limit_context=LimitContext.COHORT_CALCULATION,
                )
        except (
            ClickHouseQueryTimeOut,
            ClickHouseQueryMemoryLimitExceeded,
            ClickHouseEstimatedQueryExecutionTimeTooLong,
        ):
            # All three are "the scan is too big for a synchronous request" — timeout, memory
            # limit, and ClickHouse's own pre-execution time estimate — and get the same
            # friendly rejection instead of surfacing as a 500.
            raise ValidationError(
                "This experiment has too much exposure data to freeze instantly. "
                "Freezing very large or long-running experiments isn't supported yet."
            )

        if len(response.results) > FREEZE_EXPOSURE_MAX_EXPOSED_USERS:
            raise ValidationError(
                f"This experiment has too many exposed users (over {FREEZE_EXPOSURE_MAX_EXPOSED_USERS:,}) "
                "to freeze instantly. Freezing very large experiments isn't supported yet."
            )

        return [str(row[0]) for row in response.results]

    def _resolve_exposed_persons(self, person_uuids: list[str]) -> list[tuple[int, str]]:
        """Resolve exposed person UUIDs to (person_id, uuid) pairs, failing closed when a
        material share of the exposed set has no person profile.

        Cohort membership is person-keyed, and flag evaluation resolves distinct_id to person
        before checking it, so an exposed user without a person row (anonymous "personless"
        traffic, or a since-deleted person) can never match the snapshot cohort. Post-freeze the
        narrowed flag would stop serving such users: freezing would break "everyone already
        enrolled keeps their variant" for exactly that share of the population. Typical for
        experiments exposed on logged-out surfaces, where the share can be the majority. A small
        unresolved share is tolerated as deletion/merge noise; beyond
        FREEZE_EXPOSURE_MAX_UNRESOLVED_SHARE the freeze is rejected, before any cohort is created.

        The returned pairs are what the snapshot cohort is built from — resolution and insert
        share one (field-masked) personhog pass instead of fetching the persons twice. Membership
        is therefore snapshotted at resolve time: a person deleted or merged in the moments before
        the insert is written as an inert row rather than skipped. The user-facing outcome is
        unchanged from insert-time resolution (their distinct_id no longer resolves to a cohort
        member either way), and the cohort stays consistent with the count this guard approved.
        """
        # Opt into the concurrent personhog batch fan-out: the exposed set is large (up to
        # FREEZE_EXPOSURE_MAX_EXPOSED_USERS) and this resolve runs inline in the web request,
        # so sequential per-batch round trips would dominate the freeze duration.
        resolved_person_pairs = get_person_ids_and_uuids_by_uuids(
            self.team.id, person_uuids, concurrency=FREEZE_EXPOSURE_RESOLVE_CONCURRENCY
        )
        unresolved_count = len(person_uuids) - len(resolved_person_pairs)
        if unresolved_count == 0:
            return resolved_person_pairs
        unresolved_share = unresolved_count / len(person_uuids)
        logger.warning(
            "experiment_freeze_exposure_unresolved_persons",
            team_id=self.team.pk,
            exposed_count=len(person_uuids),
            unresolved_count=unresolved_count,
        )
        if unresolved_share > FREEZE_EXPOSURE_MAX_UNRESOLVED_SHARE:
            raise ValidationError(
                f"{unresolved_count:,} of this experiment's {len(person_uuids):,} exposed users "
                f"({unresolved_share:.0%}) are anonymous or deleted, so they have no person profile and "
                "cannot be held in a cohort. Freezing would remove their variant. Freezing exposure "
                "requires an experiment whose exposed users are identified."
            )
        return resolved_person_pairs

    def _create_exposure_snapshot_cohort(self, experiment: Experiment, id_uuid_pairs: list[tuple[int, str]]) -> Cohort:
        """Create a static cohort frozen to the given already-exposed persons (synchronous, no Celery).

        Static is required — behavioral cohorts are rejected by feature-flag validation, and a static
        snapshot is exactly what freezes enrollment. Takes the (person_id, uuid) pairs resolved by
        _resolve_exposed_persons so the insert doesn't re-fetch the persons from personhog.
        """
        cohort = Cohort.objects.create(
            team=self.team,
            name=f'{FREEZE_EXPOSURE_SNAPSHOT_NAME_PREFIX}"{experiment.name}"'[:400],
            is_static=True,
            created_by=self.user,
        )
        try:
            # raise_on_error: the batching helper otherwise swallows mid-batch failures and returns
            # normally, and a partially populated snapshot would evict every user missing from it.
            cohort.insert_users_list_by_id_uuid_pairs_skip_validation(
                id_uuid_pairs, team_id=self.team.id, raise_on_error=True
            )
        except Exception:
            # The cohort row exists but isn't referenced by anything yet — drop it so a failed
            # population doesn't leave an empty static cohort behind.
            cohort.delete()
            raise
        return cohort

    def _delete_orphaned_snapshot_cohorts(self, cohort_ids: list[int]) -> None:
        """Soft-delete freeze snapshot cohorts whose flag reference was just removed.

        The ids come from the EXPOSURE_FROZEN_COHORT_KEY stamps in the flag's filters, which
        round-trip through the flag API and are therefore user-editable — treat them as claims,
        not facts. Only delete a cohort verifiable as an orphaned freeze snapshot: named like one,
        and no longer referenced by any flag that blocks its deletion through the cohort API.
        Anything failing verification is skipped rather than fatal — a leftover
        cohort is cheaper than a blocked lifecycle action or a hijacked deletion.
        """
        for cohort in Cohort.objects.filter(team=self.team, pk__in=cohort_ids, is_static=True, deleted=False):
            if not cohort.name.startswith(FREEZE_EXPOSURE_SNAPSHOT_NAME_PREFIX):
                logger.warning(
                    "experiment_freeze_snapshot_cleanup_skipped",
                    cohort_id=cohort.pk,
                    team_id=self.team.pk,
                    reason="not_a_freeze_snapshot_name",
                )
                continue
            if get_flags_blocking_cohort_deletion(cohort):
                logger.warning(
                    "experiment_freeze_snapshot_cleanup_skipped",
                    cohort_id=cohort.pk,
                    team_id=self.team.pk,
                    reason="still_referenced_by_flags",
                )
                continue
            cohort.deleted = True
            cohort.save(update_fields=["deleted"])

    def unfreeze_exposure(self, experiment: Experiment, *, request: Any) -> Experiment:
        """Reopen enrollment on an exposure-frozen experiment.

        Inverse of freeze_exposure: strips the snapshot-cohort condition, the freeze keys, and
        the marker note from every frozen release group, restoring the flag's original targeting
        — enrolled users keep their variant by deterministic hash, new users can enroll again.
        Edits made to the frozen groups while frozen (e.g. extra conditions) are preserved; only
        the snapshot-cohort condition and freeze stamps are removed. Adding a brand-new unstamped
        group instead reopens enrollment, so that experiment reads as "running" and never reaches
        this path (see Experiment.is_exposure_frozen). The snapshot cohort is soft-deleted after
        the flag save so it doesn't accumulate as clutter.
        """
        unfreeze_started_at = time.monotonic()

        if experiment.is_draft:
            raise ValidationError("Experiment has not been launched yet.")
        if experiment.is_stopped:
            raise ValidationError("Experiment has already ended.")
        if not experiment.is_exposure_frozen:
            raise ValidationError("Experiment exposure is not frozen.")

        flag = experiment.feature_flag
        self._assert_flag_access(flag)
        new_filters, cohort_ids = _strip_frozen_exposure(flag.filters or {})

        flag._activity_trigger = self._exposure_freeze_trigger(experiment, frozen=False)
        update_flag(flag, {"filters": new_filters}, team=self.team, user=self.user, request=request)

        # Refresh so the experiment's nested flag reflects the restored filters when serialized.
        flag.refresh_from_db()
        experiment.feature_flag = flag
        flag_save_done_at = time.monotonic()

        # Only after the flag no longer references them: soft-delete the now-orphaned snapshots.
        self._delete_orphaned_snapshot_cohorts(cohort_ids)
        cohort_cleanup_done_at = time.monotonic()

        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self.user,
            was_impersonated=is_impersonated_session(request),
            item_id=experiment.pk,
            scope="Experiment",
            activity="exposure_unfrozen",
            detail=Detail(name=experiment.name),
        )

        self._report_lifecycle_event(experiment, "experiment exposure unfrozen", request=request)

        # flag_save_ms carries the on-commit flag cache rebuilds; cohort_cleanup_ms carries the
        # orphan check plus the cohort-delete cache side effects (dependency cache warm-up).
        logger.info(
            "experiment_unfreeze_exposure_timing",
            team_id=self.team.pk,
            experiment_id=experiment.pk,
            flag_save_ms=round((flag_save_done_at - unfreeze_started_at) * 1000),
            cohort_cleanup_ms=round((cohort_cleanup_done_at - flag_save_done_at) * 1000),
            total_ms=round((time.monotonic() - unfreeze_started_at) * 1000),
        )

        return experiment

    # ------------------------------------------------------------------
    # End
    # ------------------------------------------------------------------

    @transaction.atomic
    def end_experiment(
        self,
        experiment: Experiment,
        *,
        conclusion: str | None = None,
        conclusion_comment: str | None = None,
        open_cleanup_pr: bool = False,
        repository: str | None = None,
        set_repository_as_team_default: bool = False,
        request: Any | None = None,
    ) -> Experiment:
        """End a running experiment: set end_date and mark as stopped.

        Freezes the results window — experiment results will only include data
        up to end_date. Does NOT modify the feature flag; users continue to see
        their assigned variants.
        """
        if experiment.is_draft:
            raise ValidationError("Experiment has not been launched yet.")
        if experiment.is_stopped:
            raise ValidationError("Experiment has already ended.")

        experiment.end_date = timezone.now()
        experiment.conclusion = conclusion
        experiment.conclusion_comment = conclusion_comment
        self._bump_version_and_save(experiment, update_fields=["end_date", "conclusion", "conclusion_comment"])

        self._report_experiment_ended(
            experiment,
            request=request,
            open_cleanup_pr=open_cleanup_pr,
            repository=repository,
            set_repository_as_team_default=set_repository_as_team_default,
        )

        return experiment

    def _cleanup_pr_assignee_login(self) -> str | None:
        if not isinstance(self.user, User):
            return None
        # The team fallback can hold another member's login: linking an existing installation
        # copies the installer's login onto the new integration.
        login = self.user.get_github_login(include_team_fallback=False)
        if not login or not GITHUB_LOGIN_RE.fullmatch(login):
            return None
        return login

    def _maybe_open_cleanup_pr(
        self,
        experiment: Experiment,
        open_cleanup_pr: bool,
        requested_repository: str | None = None,
        set_repository_as_team_default: bool = False,
    ) -> CleanupRequestSummary:
        """When opted in (the checkbox), open a draft PR that removes the experiment's feature-flag
        code, via the Tasks engine.

        Deferred to after commit (so a rolled-back end never opens a PR) and wrapped so it can never
        break ending an experiment.
        """
        summary: CleanupRequestSummary = {
            "attempted": False,
            "repository_source": None,
            "skip_reason": None,
            "confident": None,
        }
        try:
            conclusion = experiment.conclusion or ""
            if not open_cleanup_pr:
                return summary
            if not conclusion:
                summary["skip_reason"] = "no_conclusion"
                return summary
            if experiment.is_rule_linked:
                # The cleanup plan removes a whole flag from the code, and this flag can serve other rules.
                summary["skip_reason"] = "flag_rule"
                return summary

            flag_key = experiment.get_feature_flag_key()
            target = self.get_cleanup_repository_target(experiment, requested_repository=requested_repository)
            summary["repository_source"] = target["source"]
            repository = target["repository"]
            if repository is None:
                # No safe target — skipping beats opening a PR against the wrong repo.
                summary["skip_reason"] = "no_repository"
                logger.info(
                    "experiment_cleanup_pr_skipped_no_repository",
                    experiment_id=experiment.id,
                    team_id=experiment.team_id,
                    flag_key=flag_key,
                    requested_repository=requested_repository,
                )
                return summary

            picked_repository = requested_repository if target["source"] == "explicit" else None
            if picked_repository:
                # Persist the request's choice only now that it passed the installation check —
                # a typo'd or stale name must not stick and block the single-repo fallback later.
                experiment.repository = picked_repository
                experiment.save(update_fields=["repository"])

            plan = cleanup_plan(conclusion, experiment.feature_flag.variants or [])
            prompt = build_cleanup_prompt(experiment, flag_key, plan, self._cleanup_pr_assignee_login())
            team = experiment.team
            user_id = self.user.id
            experiment_id = experiment.id

            def _open() -> None:
                try:
                    created = tasks_facade.create_and_run_task(
                        team=team,
                        title=prompt.title,
                        description=prompt.description,
                        profile=CLEANUP,
                        user_id=user_id,
                        repository=repository,
                        create_pr=True,
                        interaction_origin="experiments",
                        ai_stage="implementation",
                    )
                    # A concurrent reset may have already returned the experiment to draft —
                    # only attach the pointer while it is still ended.
                    Experiment.objects.for_team(team.id).filter(id=experiment_id, end_date__isnull=False).update(
                        flag_cleanup_task_id=created.task_id
                    )
                    # on_commit runs before the view serializes the response — reflect the id on the
                    # in-memory instance so the end/ship response already carries it.
                    experiment.flag_cleanup_task_id = created.task_id
                    if picked_repository and set_repository_as_team_default:
                        # The team default steers other experiments, so save it only once a
                        # cleanup has actually opened against the picked repo.
                        config = self._get_team_experiments_config()
                        config.flag_cleanup_repository = picked_repository
                        config.save(update_fields=["flag_cleanup_repository"])
                except Exception:
                    logger.exception("experiment_cleanup_pr_task_failed", experiment_id=experiment_id)

            transaction.on_commit(_open)
            summary["attempted"] = True
            summary["confident"] = plan.confident
            logger.info(
                "experiment_cleanup_pr_requested",
                experiment_id=experiment.id,
                team_id=experiment.team_id,
                flag_key=flag_key,
                keep_variant=plan.keep_variant,
                remove_variants=plan.remove_variants,
                confident=plan.confident,
            )
        except Exception:
            summary["skip_reason"] = "error"
            logger.exception("experiment_cleanup_pr_failed", experiment_id=experiment.id)
        return summary

    def get_cleanup_repository_target(
        self, experiment: Experiment, requested_repository: str | None = None
    ) -> CleanupRepositoryTarget:
        """Repository the cleanup PR targets: the repository requested on end/ship, else the
        experiment's saved `repository`, else the team default, else the team's only cached
        GitHub repo. Several repos (or no GitHub integration) means there is no safe target
        and the cleanup is skipped — a wrong-repo PR is worse than none.

        Returns how the target was determined (`source`) and the team's connected repositories
        (`candidates`) so the end-experiment modal can show the target or offer a picker.
        """
        # Keeps the sandbox/LLM runtime the repo-selection module pulls in off the
        # request import path.
        from products.tasks.backend.facade import repo_selection as tasks_repo_selection  # noqa: PLC0415

        cached = tasks_repo_selection.team_repository_names(experiment.team_id, team=experiment.team)
        if cached is None:
            return {"repository": None, "source": "no_integration", "candidates": []}
        candidates = sorted(cached.values(), key=str.lower)
        if not cached:
            # An integration with nothing to target is as good as none — without this, a
            # stale saved repo would report "ambiguous" and the modal would show an empty picker.
            return {"repository": None, "source": "no_integration", "candidates": []}
        explicit = requested_repository or experiment.repository
        if explicit:
            # An explicit repo must still belong to this team's installation — GitHub
            # installations can be shared, so an unchecked name could reach another
            # project's private repository through the shared credential. A stale explicit
            # value does not fall back to the single cached repo: the user pointed at a
            # specific repo, so ask again rather than silently retarget.
            if explicit.lower() in cached:
                # The stored value is lowercased on write; return GitHub's own casing.
                return {"repository": cached[explicit.lower()], "source": "explicit", "candidates": candidates}
            return {"repository": None, "source": "ambiguous", "candidates": candidates}
        team_default = self._get_team_experiments_config().flag_cleanup_repository
        if team_default and team_default.lower() in cached:
            # A stale default falls through instead of asking: it is a convenience, not
            # per-experiment intent, so it must not brick the flow when it stops matching.
            return {"repository": cached[team_default.lower()], "source": "team_default", "candidates": candidates}
        if len(cached) == 1:
            return {"repository": candidates[0], "source": "single_repo", "candidates": candidates}
        return {"repository": None, "source": "ambiguous", "candidates": candidates}

    def _report_experiment_ended(
        self,
        experiment: Experiment,
        *,
        request: Any | None = None,
        open_cleanup_pr: bool = False,
        repository: str | None = None,
        set_repository_as_team_default: bool = False,
    ) -> None:
        # The opt-in cleanup PR doesn't depend on the request — run it before the request-gated
        # analytics below so it behaves the same regardless of call context.
        cleanup = self._maybe_open_cleanup_pr(experiment, open_cleanup_pr, repository, set_repository_as_team_default)

        if request is None:
            return

        if cleanup["attempted"]:
            self._report_lifecycle_event(
                experiment,
                "experiment cleanup pr requested",
                request=request,
                extra_metadata={
                    "conclusion": experiment.conclusion,
                    "repository_source": cleanup["repository_source"],
                    "confident": cleanup["confident"],
                },
            )

        completed_metadata = experiment.get_analytics_metadata()
        completed_metadata["open_cleanup_pr"] = open_cleanup_pr
        completed_metadata["cleanup_task_attempted"] = cleanup["attempted"]
        completed_metadata["cleanup_repository_source"] = cleanup["repository_source"]
        completed_metadata["cleanup_skip_reason"] = cleanup["skip_reason"]
        completed_metadata["end_date"] = experiment.end_date.isoformat() if experiment.end_date else None
        completed_metadata["parameters"] = self._parameters_with_variant_detail(experiment)
        completed_metadata["stats_method"] = (experiment.stats_config or {}).get("method", "bayesian")
        if experiment.start_date and experiment.end_date:
            completed_metadata["duration"] = int((experiment.end_date - experiment.start_date).total_seconds())

        # Look up whether the primary metric reached significance from the
        # current stored result in Postgres (ExperimentMetricResult). This is
        # safe to call here because it's a simple indexed lookup — it reads
        # previously cached results, never triggers a ClickHouse query or
        # result computation. Returns None immediately if no results exist yet.
        try:
            primary_metric = next(iter(build_primary_calculation_configs(experiment)), None)
            outcome = (
                MetricResultStore(experiment_id=experiment.id).current_outcome(primary_metric)
                if primary_metric is not None
                else None
            )
            if outcome is not None:
                # Significance lives on each variant. The top-level `significant` is a legacy
                # field that stored results leave null. A variant's value is null when
                # validation stopped the analysis, so only computed values decide.
                computed = [
                    variant["significant"]
                    for variant in outcome.variant_results
                    if isinstance(variant.get("significant"), bool)
                ]
                if computed:
                    completed_metadata["significant"] = any(computed)
        except Exception:
            logger.exception(
                "Failed to look up metric significance",
                experiment_id=experiment.id,
            )

        # Outcome event with enriched data (duration, end_date) for analyzing experiment quality and duration patterns.
        report_user_action(
            self.user,
            "experiment completed",
            completed_metadata,
            team=experiment.team,
            request=request,
        )

        # Lifecycle event with standard experiment metadata, consistent with paused/resumed/reset tracking.
        report_user_action(
            self.user,
            "experiment stopped",
            experiment.get_analytics_metadata(),
            team=experiment.team,
            request=request,
        )

        # Skip notifying the creator when they're the one ending the experiment —
        # surfacing a notification for an action they just performed is noise.
        if experiment.created_by_id and experiment.created_by_id != self.user.id:
            try:
                significant = completed_metadata.get("significant")
                body = ""
                if significant is True:
                    body = "Primary metric: significant"
                elif significant is False:
                    body = "Primary metric: inconclusive"

                create_notification(
                    NotificationData(
                        team_id=experiment.team_id,
                        notification_type=NotificationType.EXPERIMENT_CONCLUDED,
                        priority=Priority.NORMAL,
                        title=f"Experiment concluded: {experiment.name}"[:100],
                        body=body,
                        target_type=TargetType.USER,
                        target_id=str(experiment.created_by_id),
                        resource_type="experiment",
                        resource_id=str(experiment.id),
                        source_url=f"/project/{self.team.project_id}/experiments/{experiment.id}",
                        source_type=SourceType.EXPERIMENT,
                        source_id=str(experiment.id),
                    )
                )
            except Exception as e:
                logger.exception(
                    "experiment_concluded.realtime_failed",
                    experiment_id=experiment.id,
                    error=str(e),
                )

    # ------------------------------------------------------------------
    # Reset
    # ------------------------------------------------------------------

    @transaction.atomic
    def reset_experiment(self, experiment: Experiment, *, request: Any | None = None) -> Experiment:
        """Reset an experiment back to draft state so it can be re-run.

        The feature flag's user-configured targeting stays unchanged — users continue
        to see their assigned variants. The one exception is a frozen exposure: the
        machine-added snapshot-cohort narrowing is stripped and the snapshot cohort
        deleted, because a re-launched experiment would otherwise be born frozen
        against a stale snapshot and could never enroll anyone.
        """
        if experiment.is_draft:
            raise ValidationError("Experiment is already in draft state.")
        # The rule snapshot is written once, at the first start. A reset would let a second launch replace it,
        # while the events of both runs carry the same rule ID.
        self._reject_rule_linked(
            experiment, "resetting", instead="Create a new experiment on a new experiment rule instead."
        )

        # Lock the experiment row before _clear_frozen_exposure locks the flag row, so every
        # transaction that holds both locks acquires them experiment-then-flag and can't
        # deadlock. Held until this @transaction.atomic method commits.
        locked_version = (
            Experiment.objects.select_for_update().filter(pk=experiment.pk).values_list("version", flat=True).first()
            or 0
        )

        self._clear_frozen_exposure(experiment, request=request)

        experiment.start_date = None
        experiment.end_date = None
        experiment.archived = False
        experiment.conclusion = None
        experiment.conclusion_comment = None
        # The cleanup task belongs to the ended run — keeping the pointer would resurrect a
        # stale "Cleanup PR opened" line after the experiment is re-ended without opting in.
        experiment.flag_cleanup_task_id = None

        experiment.version = locked_version + 1
        experiment.save(
            update_fields=[
                "start_date",
                "end_date",
                "archived",
                "conclusion",
                "conclusion_comment",
                "flag_cleanup_task_id",
                "version",
                "updated_at",
            ]
        )

        self._report_lifecycle_event(experiment, "experiment reset", request=request)

        return experiment

    @staticmethod
    def _exposure_freeze_trigger(experiment: Experiment, *, frozen: bool) -> Trigger:
        """Trigger for a freeze-driven flag rewrite. job_type stays in sync with the
        describer in frontend/src/scenes/feature-flags/activityDescriptions.tsx."""
        return Trigger(
            job_type="experiment_exposure_frozen" if frozen else "experiment_exposure_unfrozen",
            job_id=str(experiment.pk),
            payload={"experiment_id": experiment.pk},
        )

    def _clear_frozen_exposure(self, experiment: Experiment, *, request: Any | None) -> None:
        """Strip the exposure-freeze narrowing (if any) off the experiment's flag and drop the
        snapshot cohorts.

        Checks the group stamps rather than ``is_exposure_frozen`` on purpose: stale stamps on a
        stopped or paused experiment's flag must be cleared too, or the relaunch is born frozen.

        Reads the flag under ``select_for_update`` (the caller runs in a transaction) so a reset
        serializes with freeze_exposure's phase 2: a freeze committing mid-reset would otherwise
        stamp the flag after this method saw it stamp-free, leaving a draft experiment born frozen.
        """
        flag = (
            FeatureFlag.objects.select_for_update()
            .filter(pk=experiment.feature_flag_id, team_id=experiment.team_id)
            .first()
        )
        if flag is None or flag.deleted:
            return
        stripped_filters, cohort_ids = _strip_frozen_exposure(flag.filters or {})
        if stripped_filters == (flag.filters or {}):
            return

        # The reset strips the freeze narrowing, so tag the write like an unfreeze.
        flag._activity_trigger = self._exposure_freeze_trigger(experiment, frozen=False)
        if request is not None:
            self._assert_flag_access(flag)
            update_flag(flag, {"filters": stripped_filters}, team=self.team, user=self.user, request=request)
        else:
            # Non-HTTP callers have no acting user: a system write (user=None) skips the
            # approval gate — this runs inside the caller's transaction, where an
            # ApprovalRequired could never surface as a 409/change request anyway.
            update_flag(flag, {"filters": stripped_filters}, team=self.team, user=None)

        flag.refresh_from_db()
        experiment.feature_flag = flag
        self._delete_orphaned_snapshot_cohorts(cohort_ids)

    # ------------------------------------------------------------------
    # Ship variant
    # ------------------------------------------------------------------

    # Note that this action is not @transaction.atomic. This is because we go through
    # the FeatureFlagSerializer approval workflow, which conflicts with atomic. Since
    # this action were two separate calls from the frontend, having both calls coming
    # from the backend is already more robust (while not ideal).
    def ship_variant(
        self,
        experiment: Experiment,
        variant_key: str,
        *,
        release_to_everyone: bool = False,
        conclusion: str | None = None,
        conclusion_comment: str | None = None,
        open_cleanup_pr: bool = False,
        repository: str | None = None,
        set_repository_as_team_default: bool = False,
        request: Any,
    ) -> Experiment:
        """Ship a variant and (optionally) end the experiment.

        Updates the feature flag so the selected variant gets 100% of the variant
        distribution. By default (``release_to_everyone=False``) existing release
        conditions on the flag are preserved untouched — the variant is served
        only to users who already match them, and any per-user variant overrides
        continue to apply. Pass ``release_to_everyone=True`` to also prepend a
        catch-all release condition that rolls the variant out to 100% of users
        (overrides any existing release conditions and per-user overrides).

        Can be called on both running and stopped experiments — supports the
        workflow where a user ends an experiment first, then ships the winner
        later. If the experiment is still running it will be ended atomically.

        The flag update goes through FeatureFlagSerializer so that the approval
        workflow (@approval_gate) is honoured. If change-request approval is
        required the serializer raises ApprovalRequired, the experiment is NOT
        ended, and a 409 is returned to the caller.

        ``request`` is required because the FeatureFlagSerializer needs a real
        request with authentication and session context for approval policy
        evaluation.
        """
        if experiment.is_draft:
            raise ValidationError("Experiment has not been launched yet.")
        self._reject_rule_linked(
            experiment, "shipping a variant", instead="End the experiment, then replace the rule on the feature flag."
        )

        flag = experiment.feature_flag
        if not flag:
            raise ValidationError("Experiment does not have a linked feature flag.")
        self._assert_flag_access(flag)

        # A frozen experiment's release groups carry a machine-added snapshot-cohort condition.
        # Shipping a winner ends the enrollment freeze by definition, so strip it in the same flag
        # write: preserved, it would lock the shipped variant to the stale snapshot forever in the
        # default mode, and linger as dead weight below the catch-all in release_to_everyone mode.
        base_filters, frozen_cohort_ids = _strip_frozen_exposure(flag.filters)

        # Update the flag through the gated write to preserve the approval
        # workflow. If change-request approval is required, this raises
        # ApprovalRequired which surfaces as a 409 to the caller. The
        # experiment is NOT ended until the change request is approved and
        # the user retries. base_filters folds the freeze-strip above into
        # this same write: one approval-gate trip, one activity-log entry.
        ship_flag_variant(
            flag,
            variant_key,
            release_to_everyone=release_to_everyone,
            release_condition_description="Added automatically when the experiment was ended to keep only one variant.",
            base_filters=base_filters,
            team=self.team,
            user=self.user,
            request=request,
        )

        # Refresh the flag instance so the experiment's nested flag reflects
        # the updated filters when serialized in the response.
        flag.refresh_from_db()

        # Only now that the stripped filters are persisted: the freeze snapshot cohorts are no
        # longer referenced by the flag, so clean them up. A failed save above (e.g.
        # ApprovalRequired) leaves the flag frozen and still serving from the cohorts.
        if frozen_cohort_ids:
            self._delete_orphaned_snapshot_cohorts(frozen_cohort_ids)

        # End the experiment only if it's still running
        was_running = experiment.is_running
        shipped_fields: list[str] = []
        if was_running:
            experiment.end_date = timezone.now()
            shipped_fields.append("end_date")
        if conclusion is not None:
            experiment.conclusion = conclusion
            shipped_fields.append("conclusion")
        if conclusion_comment is not None:
            experiment.conclusion_comment = conclusion_comment
            shipped_fields.append("conclusion_comment")
        self._bump_version_and_save(experiment, update_fields=shipped_fields)

        # The flag rewrite logs under the FeatureFlag scope and the experiment save logs only
        # end_date/conclusion, so without this entry the History tab never names the shipped variant.
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self.user,
            was_impersonated=is_impersonated_session(request) if request else False,
            item_id=experiment.pk,
            scope="Experiment",
            activity="variant_shipped",
            detail=Detail(
                name=experiment.name,
                changes=[Change(type="Experiment", action="created", field="shipped_variant", after=variant_key)],
            ),
        )

        self._report_experiment_variant_shipped(
            experiment, variant_key=variant_key, release_to_everyone=release_to_everyone, request=request
        )
        if was_running:
            self._report_experiment_ended(
                experiment,
                request=request,
                open_cleanup_pr=open_cleanup_pr,
                repository=repository,
                set_repository_as_team_default=set_repository_as_team_default,
            )

        return experiment

    def _report_experiment_variant_shipped(
        self,
        experiment: Experiment,
        *,
        variant_key: str,
        release_to_everyone: bool = False,
        request: Any | None = None,
    ) -> None:
        self._report_lifecycle_event(
            experiment,
            "experiment variant shipped",
            request=request,
            extra_metadata={
                "variant_key": variant_key,
                "release_to_everyone": release_to_everyone,
                "parameters": self._parameters_with_variant_detail(experiment),
            },
        )

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------

    # Not @transaction.atomic: the gated feature-flag write
    # (_sync_feature_flag_on_update) goes through the FeatureFlagSerializer approval
    # workflow, which conflicts with atomic — an ApprovalRequired propagating out of
    # an atomic block would roll back the just-created pending ChangeRequest. That flag
    # write runs first, outside any transaction; the experiment-state writes that follow
    # are wrapped in a narrow `with transaction.atomic()` block so they stay all-or-nothing.
    def _bump_version_and_save(self, experiment: Experiment, *, update_fields: list[str]) -> None:
        """Persist a lifecycle change under a row lock so the concurrency token stays reliable.

        Locking the experiment row serializes the version bump against any concurrent
        writer — including ``update_experiment``, which takes the same lock — so two racing
        saves can't both land on the same version. The scoped ``update_fields`` write touches
        only the columns this transition owns, so it can't revert metric collections a
        concurrent update committed after this request loaded the row.

        Lock ordering: callers that also lock the linked feature-flag row must take this
        experiment lock first (see ``reset_experiment`` / ``archive_experiment``), so every
        transaction holding both acquires them experiment-then-flag and can't deadlock.
        """
        with transaction.atomic():
            locked_version = (
                Experiment.objects.select_for_update()
                .filter(pk=experiment.pk)
                .values_list("version", flat=True)
                .first()
                or 0
            )
            experiment.version = locked_version + 1
            experiment.save(update_fields=[*update_fields, "version", "updated_at"])

    def _report_update_conflict(
        self,
        experiment: Experiment,
        *,
        request: Any | None,
        resolution: Literal["merged", "rejected", "noop"],
        versions_behind: int,
        base_snapshot_sent: bool,
        merged_fields: list[str] | None = None,
        conflict: ExperimentVersionConflict | None = None,
    ) -> None:
        """Post-deploy telemetry for stale writes: chart "experiment update concurrency"
        broken down by ``resolution`` to watch the merged/noop/409 ratio; ``conflicting_fields``
        shows what users trip on."""
        if request is None:
            return
        metadata = experiment.get_analytics_metadata()
        metadata.update(
            {
                "resolution": resolution,
                "versions_behind": versions_behind,
                "base_snapshot_sent": base_snapshot_sent,
            }
        )
        if merged_fields:
            metadata["merged_fields"] = merged_fields
        if conflict is not None:
            metadata["conflicting_fields"] = conflict.conflicting_fields
            metadata["conflicting_metric_uuids_count"] = len(conflict.conflicting_metric_uuids)
        report_user_action(self.user, "experiment update concurrency", metadata, team=experiment.team, request=request)

    @staticmethod
    def _current_saved_metric_link_dicts(experiment: Experiment) -> list[dict]:
        return [
            {"id": link.saved_metric_id, "metadata": link.metadata or {}}
            for link in experiment.experimenttosavedmetric_set.all()
        ]

    @staticmethod
    def _current_scalar_values(experiment: Experiment, update_data: Mapping) -> dict[str, Any]:
        """The stored values scalar payload fields resolve against, keyed by payload field name.

        ``holdout`` reads the id column directly so the comparison never fetches the related row.
        """
        return {
            field: (experiment.holdout_id if field == "holdout" else getattr(experiment, field, _SCALAR_MISSING))
            for field in update_data
            if field not in CONCURRENCY_MERGEABLE_FIELDS and field != "feature_flag_key"
        }

    def _update_is_noop(
        self,
        experiment: Experiment,
        update_data: Mapping,
        saved_metrics_data: list[dict] | None,
    ) -> bool:
        """Whether applying the update to ``experiment``'s current (freshly re-read) state
        would change nothing.

        Comparisons reuse the concurrency merge views so server-derived churn does not read
        as a difference: metric ``fingerprint``s are recomputed on every write and stripped
        by ``_metric_merge_view``, and ``parameters`` is compared flag-stripped by
        ``_scalar_merge_view``. ``saved_metrics_data`` carries the payload's saved-metric
        links when the update includes them (the caller pops them out of ``update_data``);
        pass ``None`` when the update does not touch them.
        """
        for field, stored_value in self._current_scalar_values(experiment, update_data).items():
            if _scalar_merge_view(field, update_data[field]) != _scalar_merge_view(field, stored_value):
                return False
        for field in ("metrics", "metrics_secondary"):
            if field in update_data and _metric_list_view(update_data[field]) != _metric_list_view(
                getattr(experiment, field)
            ):
                return False
        for field in ("primary_metrics_ordered_uuids", "secondary_metrics_ordered_uuids"):
            if field in update_data and list(update_data[field] or []) != list(getattr(experiment, field) or []):
                return False
        if saved_metrics_data is not None and _links_by_id(saved_metrics_data) != _links_by_id(
            self._current_saved_metric_link_dicts(experiment)
        ):
            return False
        return True

    def _resolve_concurrent_update(
        self,
        experiment: Experiment,
        update_data: dict,
        original: Mapping | None,
        current_version: int,
    ) -> None:
        """Resolve a stale write (client version behind the row) against the current state.

        The metric collections merge per uuid (each metric's server-assigned uuid preserves
        intent across concurrent edits), and a client-supplied ordering array is taken as sent,
        because it is a display hint that ranks unknown uuids last. Scalar fields merge
        per field against their base value in ``original`` (see ``_resolve_scalar_updates``):
        only a same-field double edit conflicts, so background writers bumping the version
        (e.g. the running-time calculator auto-save) don't fail unrelated scalar saves.
        Either side's changes never block a write that omits the field — a PATCH that omits
        a field cannot clobber it. Mutates ``update_data`` in place, or raises
        ``ExperimentVersionConflict``.
        """
        if original is None:
            raise ExperimentVersionConflict(current_version=current_version)

        scalar_conflicts = _resolve_scalar_updates(
            update_data, original, self._current_scalar_values(experiment, update_data)
        )
        if scalar_conflicts:
            raise ExperimentVersionConflict(
                f"This experiment changed since you loaded it, and your update changes fields that "
                f"can't be merged ({', '.join(scalar_conflicts)}). Review the latest changes and try again.",
                current_version=current_version,
                conflicting_fields=scalar_conflicts,
            )

        conflict_uuids: list[str] = []
        for field in ("metrics", "metrics_secondary"):
            if field in update_data:
                merged, conflicts = _merge_metric_arrays(
                    original.get(field) or [],
                    getattr(experiment, field) or [],
                    update_data.get(field) or [],
                )
                update_data[field] = merged
                conflict_uuids.extend(conflicts)
        if "saved_metrics_ids" in update_data:
            merged_links, link_conflicts = _merge_saved_metric_links(
                original.get("saved_metrics_ids") or [],
                self._current_saved_metric_link_dicts(experiment),
                update_data.get("saved_metrics_ids") or [],
            )
            update_data["saved_metrics_ids"] = merged_links
            conflict_uuids.extend(link_conflicts)
        if conflict_uuids:
            raise ExperimentVersionConflict(
                "A metric on this experiment changed since you loaded it. Review the latest changes and try again.",
                current_version=current_version,
                conflicting_metric_uuids=conflict_uuids,
            )

    def update_experiment(
        self,
        experiment: Experiment,
        update_data: dict,
        *,
        feature_flag_config: dict | None = None,
        serializer_context: dict | None = None,
        allow_unknown_events: bool = False,
        event_source: EventSource | None = None,
        deprecated_flag_config_changed: bool = False,
    ) -> Experiment:
        """Update an experiment with full business-logic validation.

        ``update_data`` mirrors the DRF ``validated_data`` dict produced by
        ``ExperimentSerializer``.  The caller is responsible for DRF-level input
        validation (field types, metric schema, etc.) before calling this method.
        It sets the holdout with ``holdout_id``: the id of a holdout of the team, or None to clear it.

        ``feature_flag_config`` is the flag's own write shape (``{filters, ensure_experience_continuity}``),
        synced onto the linked flag with object-PATCH semantics (config it omits is preserved).

        ``event_source`` attributes the "experiment updated" event for non-HTTP callers,
        mirroring ``create_experiment``.

        ``deprecated_flag_config_changed`` records (for the "experiment updated" event) that the
        serializer copy-forward turned deprecated ``parameters`` flag config into a real flag write;
        the direct-caller derivation below sets it too. It is the gate for retiring the copy-forward.

        ``update_data`` may carry two opt-in concurrency keys, ``version`` (the version the client
        last read) and ``original_experiment`` (the state it last saw): a stale write is then merged
        per metric uuid where safe and rejected with ``ExperimentVersionConflict`` (409) otherwise.
        A versioned write that races the row lock but would change nothing against the committed
        state (a duplicate dispatch, or a retry of a request that landed) succeeds as a no-op
        without bumping ``version``. Without the keys the write applies as-is; ``version`` is
        bumped on every save.
        """
        # The concurrency merge, the payload checks and the flag sync below read the holdout row under its model
        # field name, so the row is loaded before any of them.
        if "holdout_id" in update_data:
            holdout_id = update_data.pop("holdout_id")
            update_data["holdout"] = (
                None if holdout_id is None else ExperimentHoldout.objects.get(pk=holdout_id, team_id=self.team.id)
            )
        update_feature_flag_params = update_data.pop("update_feature_flag_params", False)
        client_version = update_data.pop("version", None)
        original_experiment = update_data.pop("original_experiment", None)
        report_request = serializer_context.get("request") if serializer_context else None

        # --- optimistic concurrency (opt-in) ---------------------------------
        # Resolve a stale write against the current row *before* any validation or
        # side effect, so it can neither silently clobber concurrent changes nor
        # persist a flag change ahead of a conflict. The refresh is unlocked; the
        # row lock inside the transaction below re-checks the version, so a writer
        # racing this window still conflicts (or no-ops, when the surviving update
        # matches what the racer committed) instead of interleaving.
        resolution_version: int | None = None
        if client_version is not None:
            experiment.refresh_from_db()
            current_version = experiment.version or 0
            if client_version != current_version:
                try:
                    self._resolve_concurrent_update(experiment, update_data, original_experiment, current_version)
                except ExperimentVersionConflict as conflict:
                    self._report_update_conflict(
                        experiment,
                        request=report_request,
                        resolution="rejected",
                        versions_behind=current_version - client_version,
                        base_snapshot_sent=original_experiment is not None,
                        conflict=conflict,
                    )
                    raise
                self._report_update_conflict(
                    experiment,
                    request=report_request,
                    resolution="merged",
                    versions_behind=current_version - client_version,
                    base_snapshot_sent=True,
                    merged_fields=sorted(set(update_data) - {"feature_flag_key"}),
                )
            resolution_version = current_version

        # Snapshot before the update to diff what actually changed. The activity-log diff
        # misses the saved-metric M2M, so capture its signature separately, before the sync
        # below mutates it. Skip the reads when neither channel will report.
        should_report_update = report_request is not None or event_source is not None
        before_update = experiment._get_before_update() if should_report_update else None
        before_saved_metrics = self._saved_metric_signature(experiment) if should_report_update else frozenset()

        if "saved_metrics_ids" in update_data:
            self.validate_saved_metrics_ids(update_data["saved_metrics_ids"], self.team.id)
            saved_metric_uuids = self._collect_saved_metric_uuids(update_data["saved_metrics_ids"])
            # A stored inline metric can carry the uuid of a shared metric this update links, for
            # example one promoted from it. Send that list through the uuid assignment below so the
            # inline copy gets a fresh uuid and the two metrics stop sharing results.
            for field in ("metrics", "metrics_secondary"):
                stored_metrics = getattr(experiment, field) or []
                if field not in update_data and any(m.get("uuid") in saved_metric_uuids for m in stored_metrics):
                    update_data[field] = deepcopy(stored_metrics)

        # Seed the uniqueness set with uuids an inline metric must not reuse, because results,
        # fingerprints and the ordering are keyed by uuid:
        # - the stored inline metric list NOT being updated (a primary-only
        #   update must not collide with the stored secondary, and vice versa).
        # - saved-metric query uuids (post-update set: the payload's
        #   saved_metrics_ids if supplied, otherwise the experiment's current
        #   links).
        seen_metric_uuids: set[str] = set()
        if "metrics" in update_data and "metrics_secondary" not in update_data:
            for metric in experiment.metrics_secondary or []:
                if uuid := metric.get("uuid"):
                    seen_metric_uuids.add(uuid)
        if "metrics_secondary" in update_data and "metrics" not in update_data:
            for metric in experiment.metrics or []:
                if uuid := metric.get("uuid"):
                    seen_metric_uuids.add(uuid)
        if "saved_metrics_ids" in update_data:
            seen_metric_uuids |= saved_metric_uuids
        else:
            for link in experiment.experimenttosavedmetric_set.select_related("saved_metric").all():
                if link.saved_metric.query and (uuid := link.saved_metric.query.get("uuid")):
                    seen_metric_uuids.add(uuid)

        # Regenerated dups need no ordering remap: the incumbent keeps the original uuid, so an
        # ordering entry for it stays valid, and the ordering ranks a uuid it does not list last.

        # `metrics`/`metrics_secondary` are whole-array fields, so changing one metric
        # means resending them all. A metric already on the experiment has been through
        # this check (or was deliberately allowed past it), so re-validating it lets one
        # stale event name or deleted action block edits that don't touch it. Both
        # sections are pooled: moving a metric between them changes which array holds
        # it, not which entity it references. Read before the update is applied, so
        # these are the stored references.
        persisted_event_names, persisted_action_ids = extract_entity_nodes(
            [*(experiment.metrics or []), *(experiment.metrics_secondary or [])]
        )

        if "metrics" in update_data:
            update_data["metrics"] = self._assign_uuids_to_metrics(update_data["metrics"], seen=seen_metric_uuids)
            self.validate_experiment_metrics(update_data["metrics"])
            validate_metric_action_ids(
                update_data["metrics"], self.team, user=self.user, known_action_ids=persisted_action_ids
            )
            if not allow_unknown_events:
                self.validate_metric_event_names(update_data["metrics"], known_event_names=persisted_event_names)
        if "metrics_secondary" in update_data:
            update_data["metrics_secondary"] = self._assign_uuids_to_metrics(
                update_data["metrics_secondary"], seen=seen_metric_uuids
            )
            self.validate_experiment_metrics(update_data["metrics_secondary"])
            validate_metric_action_ids(
                update_data["metrics_secondary"], self.team, user=self.user, known_action_ids=persisted_action_ids
            )
            if not allow_unknown_events:
                self.validate_metric_event_names(
                    update_data["metrics_secondary"], known_event_names=persisted_event_names
                )

        if "saved_metrics_ids" in update_data:
            _, linked_action_ids = extract_entity_nodes(
                [
                    link.saved_metric.query
                    for link in experiment.experimenttosavedmetric_set.select_related("saved_metric")
                    if link.saved_metric.query
                ]
            )
            validate_metric_action_ids(
                self._collect_saved_metric_queries(update_data["saved_metrics_ids"]),
                self.team,
                user=self.user,
                known_action_ids=persisted_action_ids | linked_action_ids,
                require_existing=False,
            )

        validate_warehouse_metrics(
            [
                *(update_data.get("metrics") or []),
                *(update_data.get("metrics_secondary") or []),
                *self._collect_saved_metric_queries(update_data.get("saved_metrics_ids")),
            ],
            team=self.team,
            user=self.user,
        )
        # An update keeps the criteria as the client sent them. A filled-in default would move the legacy
        # calculation key, which hashes the stored criteria, and so reset the results. The warehouse-native
        # rule is the exception, because the runner refuses the experiment until the setting is stored off.
        if warehouse_native_exposure_config(update_data.get("exposure_criteria")) is not None:
            update_data = {
                **update_data,
                "exposure_criteria": self._apply_exposure_criteria_defaults(update_data["exposure_criteria"]),
            }
        if warehouse_native_exposure_config(
            update_data.get("exposure_criteria", experiment.exposure_criteria)
        ) is not None and update_data.get("only_count_matured_users", experiment.only_count_matured_users):
            update_data = {**update_data, "only_count_matured_users": False}
        if _WAREHOUSE_NATIVE_SOURCE_FIELDS & update_data.keys():
            # The rule spans the exposure and every metric, so the fields left out of the update are read
            # from the experiment. An update that touches none of them skips the check, so a connection
            # removed later does not block an unrelated edit.
            if "saved_metrics_ids" in update_data:
                saved_metric_queries = self._collect_saved_metric_queries(update_data["saved_metrics_ids"])
            else:
                saved_metric_queries = self._linked_saved_metric_queries(experiment)
            validate_experiment_warehouse_native_sources(
                exposure_criteria=update_data.get("exposure_criteria", experiment.exposure_criteria),
                metrics=[
                    *(update_data.get("metrics", experiment.metrics) or []),
                    *(update_data.get("metrics_secondary", experiment.metrics_secondary) or []),
                    *saved_metric_queries,
                ],
                team=self.team,
                user=self.user,
            )
        elif update_data.get("start_date") is not None and experiment.start_date is None:
            self.assert_user_may_run_warehouse_native_sources(experiment)
        context = serializer_context or self._build_serializer_context()
        feature_flag = experiment.feature_flag

        # Direct service callers (no serializer) may still send flag config through the deprecated
        # `parameters` keys instead of `feature_flag_config`. Translate them here so the flag write
        # below still runs through the approval gate — otherwise the write is skipped and the edit is
        # silently dropped (and the gate bypassed). No double-write on the HTTP path: the serializer
        # strips these keys from `parameters` and passes an explicit `feature_flag_config`.
        if feature_flag_config is None:
            derived_flag_config = self.feature_flag_config_from_parameters(update_data.get("parameters"))
            if derived_flag_config is not None:
                feature_flag_config = derived_flag_config
                deprecated_flag_config_changed = True

        self._validate_update_payload(experiment, update_data, feature_flag, feature_flag_config)

        update_saved_metrics = "saved_metrics_ids" in update_data
        saved_metrics_data: list[dict] = update_data.pop("saved_metrics_ids", []) or []
        update_data.pop("feature_flag_key", None)

        # --- validate updated fields (BEFORE any mutation) --------------------
        # Run the pure payload validations that can raise 400 *before* the flag
        # write below. PostHog has no ATOMIC_REQUESTS, so _sync_feature_flag_on_update
        # autocommits; validating after it would let an invalid payload persist a
        # flag change while the request still 400s, leaving the flag and experiment
        # inconsistent. These checks read update_data + the experiment only (no DB
        # writes), so they are safe to hoist ahead of the flag write.
        # Revalidate the baseline whenever either side of the constraint changes:
        # the stats_config itself, or the variant set it references. A variants-only
        # PATCH (e.g. updateDistribution) that renames/removes the current baseline
        # must not leave a dangling baseline_variant_key behind. Launching via PATCH
        # (start_date) also runs this so the flag's current variants get a pinned
        # baseline exactly like the dedicated launch action.
        update_variants = self._flag_config_variants(feature_flag_config)
        stats_config_updated = "stats_config" in update_data
        launching = experiment.is_draft and update_data.get("start_date") is not None
        returning = (experiment.archived or experiment.deleted) and not (
            update_data.get("archived", experiment.archived) or update_data.get("deleted", experiment.deleted)
        )
        if launching or returning:
            self.reject_deleted_cohorts(
                experiment,
                action="launching" if launching else "unarchiving" if experiment.archived else "restoring",
                update_data=update_data,
                saved_metric_ids=list(_links_by_id(saved_metrics_data)) if update_saved_metrics else None,
            )
        durable_baseline_pin: dict | None = None
        if stats_config_updated or update_variants is not None or launching:
            variant_keys = self._resolved_variant_keys(experiment, feature_flag_config)
            current_variant_keys = self._variant_keys(self._flag_variants(experiment))
            effective_stats_config = update_data.get("stats_config", experiment.stats_config)
            self.validate_stats_config(effective_stats_config, variant_keys)

            # `type` is immutable on update (rejected by _validate_update_payload's
            # allowlist), so the persisted value is the effective one.
            if update_variants is not None:
                self._assert_web_experiment_has_control(experiment.type, variant_keys)

            # A variants update can leave an absent baseline pointing at an
            # order-sensitive default — pin the currently effective baseline, like on
            # create. When the flag write below is approval-gated, the approved change
            # request later applies flag-side only, so the pin must also be committed
            # independently of this update (durable_baseline_pin, persisted before the
            # flag write).
            materialized = self._materialize_baseline_variant_key(
                effective_stats_config, variant_keys, current_variant_keys=current_variant_keys
            )
            if materialized is not effective_stats_config:
                update_data["stats_config"] = materialized
            if update_variants is not None:
                pinned = self._materialize_baseline_variant_key(
                    experiment.stats_config, variant_keys, current_variant_keys=current_variant_keys
                )
                if pinned is not experiment.stats_config:
                    durable_baseline_pin = pinned

        # Validate excluded_variants against the resolved flag variants — no
        # feature_flag_variants resend required. The stored list is revalidated too
        # whenever the variant set or baseline moves under it (e.g. a variants update
        # must not silently leave the baseline excluded, breaking result queries).
        if "excluded_variants" in update_data or stats_config_updated or update_variants is not None or launching:
            effective_excluded = (
                update_data["excluded_variants"] if "excluded_variants" in update_data else experiment.excluded_variants
            )
            if effective_excluded:
                # Not hoisted from the block above: the materialization there may have
                # replaced update_data["stats_config"] with a pinned baseline, which this
                # check must see. variant_keys is re-derived (same value) only because this
                # branch also runs for excluded_variants-only PATCHes that skip that block.
                variant_keys = self._resolved_variant_keys(experiment, feature_flag_config)
                effective_stats_config = update_data.get("stats_config", experiment.stats_config)
                baseline_key = get_baseline_variant_key(effective_stats_config, variant_keys)
                self._validate_excluded_variant_keys(effective_excluded, variant_keys, baseline_key)

        # Defense-in-depth: only validate the inline metric lists this update
        # is actually touching. Dedup-on-input has already made these lists
        # unique; validating the stored arrays would block a soft-delete (or any
        # other PATCH) on rows that pre-date the dedup logic.
        if "metrics" in update_data or "metrics_secondary" in update_data:
            self.validate_no_duplicate_metric_uuids(update_data.get("metrics"), update_data.get("metrics_secondary"))

        # --- durable baseline pin (BEFORE the flag write) ---------------------
        # An approval-gated variants change raises ApprovalRequired below, aborting the
        # rest of this update, and the approved ChangeRequest later applies flag-side
        # only — it never re-enters this service. So the pin is committed on its own
        # first. It restates the currently effective baseline, which makes it a no-op
        # if the change request is rejected.
        if durable_baseline_pin is not None:
            experiment.stats_config = durable_baseline_pin
            experiment.save(update_fields=["stats_config", "updated_at"])

        # Before the flag writes below, which commit on their own, so a refused update changes nothing.
        compiled_saved_metric_queries = self._enforce_changed_metrics_compile(
            experiment, update_data, saved_metrics_data if update_saved_metrics else None
        )

        # --- feature flag sync (OUTSIDE the atomic block) ---------------------
        # The flag write goes through the FeatureFlagSerializer approval gate.
        # It runs before (and outside) the experiment-state transaction below so
        # that an ApprovalRequired propagating out of serializer.save() leaves the
        # just-created pending ChangeRequest intact — wrapping it in atomic would
        # roll the CR back, leaving an approver with nothing to act on. This mirrors
        # launch/pause/resume/ship_variant, which gate the flag write non-atomically
        # for the same reason. The flag write does not depend on any of the
        # experiment-state writes below, so hoisting it is safe.
        self._sync_feature_flag_on_update(
            experiment, update_data, feature_flag, context, update_feature_flag_params, feature_flag_config
        )

        # --- feature flag activation on launch (OUTSIDE the atomic block) -----
        # Setting a start_date on a draft launches it, which activates the linked
        # flag. Route that flip through the approval gate — exactly like
        # launch_experiment — so an enable policy can't be bypassed by launching
        # via update_experiment. Runs outside the transaction for the same reason
        # as the sync above: an ApprovalRequired must leave the pending
        # ChangeRequest intact rather than roll it back.
        if experiment.is_draft and update_data.get("start_date") is not None:
            self._assert_flag_access(feature_flag)
            set_flag_active(feature_flag, True, team=self.team, user=self.user, request=context.get("request"))

        with transaction.atomic():
            # Row lock: serializes concurrent updaters and re-checks the version the
            # concurrency resolution above was computed against (that read was unlocked).
            # Caveat: the flag sync above already ran outside this transaction (it must —
            # see the comment there), so a 409 raised here leaves a flag change persisted
            # without its experiment write. The window is the few ms between the unlocked
            # resolution read and this lock, and the frontend's metric writes never carry
            # flag config, so in practice this stays theoretical.
            locked_version = (
                Experiment.objects.select_for_update()
                .filter(pk=experiment.pk)
                .values_list("version", flat=True)
                .first()
                or 0
            )
            if resolution_version is not None and locked_version != resolution_version:
                # A writer committed in the window between the unlocked resolution read and
                # this lock. The dominant case is a duplicate of this very request (the UI
                # dispatching one save twice, or an API client retrying after a timeout), so
                # re-read the row (stable under the lock) and skip the save when the surviving
                # update would change nothing: succeeding is honest, because the requested
                # state is exactly what is stored, and the flag sync above wrote the same flag
                # config the winning twin synced. No version bump either, since a second bump
                # for one logical change would re-stale every other open tab.
                experiment.refresh_from_db()
                if self._update_is_noop(experiment, update_data, saved_metrics_data if update_saved_metrics else None):
                    self._report_update_conflict(
                        experiment,
                        request=report_request,
                        resolution="noop",
                        versions_behind=locked_version - client_version,
                        base_snapshot_sent=original_experiment is not None,
                    )
                    return experiment
                locked_conflict = ExperimentVersionConflict(current_version=locked_version)
                if client_version is not None:
                    self._report_update_conflict(
                        experiment,
                        request=report_request,
                        resolution="rejected",
                        versions_behind=locked_version - client_version,
                        base_snapshot_sent=original_experiment is not None,
                        conflict=locked_conflict,
                    )
                raise locked_conflict
            update_data["version"] = locked_version + 1

            # --- saved metrics sync (update-in-place) -----------
            if update_saved_metrics:
                self._lock_compiled_saved_metric_queries(compiled_saved_metric_queries)
                existing_links = {
                    link.saved_metric_id: link
                    for link in experiment.experimenttosavedmetric_set.select_related("saved_metric").all()
                }

                new_saved_metric_ids = {sm["id"] for sm in saved_metrics_data}
                existing_saved_metric_ids = set(existing_links.keys())

                # Delete links no longer in the list (one by one to trigger activity logging)
                to_delete = existing_saved_metric_ids - new_saved_metric_ids
                for saved_metric_id in to_delete:
                    existing_links[saved_metric_id].delete()

                # Update or create links
                for saved_metric_data in saved_metrics_data:
                    saved_metric_id = saved_metric_data["id"]
                    new_metadata = saved_metric_data.get("metadata") or {}

                    if saved_metric_id in existing_links:
                        existing_link = existing_links[saved_metric_id]
                        if (existing_link.metadata or {}) != new_metadata:
                            existing_link.metadata = new_metadata
                            existing_link.save(update_fields=["metadata", "updated_at"])
                    else:
                        _create_saved_metric_link(
                            experiment_id=experiment.id,
                            saved_metric_id=saved_metric_id,
                            metadata=new_metadata,
                            context=context,
                        )

            # (stats_config / excluded_variants / duplicate-metric-uuid validation
            # runs before the flag write above so a 400 can't leave a committed flag
            # change behind.)

            # --- fingerprint recalculation -------------------------------------
            start_date = update_data.get("start_date", experiment.start_date)
            stats_config = update_data.get("stats_config", experiment.stats_config)
            exposure_criteria = update_data.get("exposure_criteria", experiment.exposure_criteria)
            only_count_matured_users = update_data.get("only_count_matured_users", experiment.only_count_matured_users)
            # Canonical excluded_variants for fingerprints: prefer an explicit column update,
            # otherwise the stored canonical value. So a client PATCHing only excluded_variants
            # still fingerprints with the new exclusions.
            if "excluded_variants" in update_data:
                excluded_variants = update_data["excluded_variants"]
            else:
                excluded_variants = experiment.excluded_variants or []

            calculation_settings = ExperimentCalculationSettings.from_configuration(
                team=self.team,
                feature_flag=experiment.feature_flag,
                start_date=start_date,
                stats_config=stats_config,
                exposure_criteria=exposure_criteria,
                only_count_matured_users=only_count_matured_users,
                excluded_variants=excluded_variants,
                rule=settings_rule(experiment),
            )
            for metric_field, role in _INLINE_METRIC_FIELD_ROLES:
                metrics = update_data.get(metric_field, getattr(experiment, metric_field, None))
                if metrics:
                    update_data[metric_field] = stamp_calculation_keys(metrics, role, calculation_settings)

            # --- apply changes and save ----------------------------------------
            # Feature-flag config was already synced to the flag above; strip it so it is not mirrored
            # into the deprecated `parameters` column. Reads re-derive it from the flag.
            if update_data.get("parameters") is not None:
                update_data["parameters"] = self.strip_feature_flag_config(update_data["parameters"])
            for attr, value in update_data.items():
                setattr(experiment, attr, value)
            experiment.save()

        if should_report_update:
            changed_fields = self._compute_changed_fields(
                experiment, before_update=before_update, before_saved_metrics=before_saved_metrics
            )
            # A deprecated flag-only PATCH strips its keys from `parameters` before the row is saved, so
            # it can leave `changed_fields` empty while still moving flag config. Report anyway when a
            # deprecated flag write landed, else the deprecation-bake signal under-counts legacy traffic.
            if (
                changed_fields and changed_fields != RUNNING_TIME_ONLY_CHANGED_FIELDS
            ) or deprecated_flag_config_changed:
                self._report_experiment_updated(
                    experiment,
                    changed_fields=changed_fields,
                    request=report_request,
                    event_source=event_source,
                    deprecated_config_changed=deprecated_flag_config_changed,
                )

        if launching:
            if not _is_imported_concluded(experiment):
                self._report_experiment_launched(
                    experiment,
                    launch_path="update_start_date",
                    request=report_request,
                    event_source=event_source,
                )
            self._notify_experiment_launched(experiment)

        return experiment

    def _sync_feature_flag_on_update(
        self,
        experiment: Experiment,
        update_data: dict,
        feature_flag: FeatureFlag,
        context: dict,
        update_feature_flag_params: bool,
        feature_flag_config: dict | None = None,
    ) -> None:
        """Sync the experiment's feature_flag config/holdout to the linked flag THROUGH the approval gate.

        Draft experiments always sync the feature_flag config to the linked flag.
        Running experiments only sync when update_feature_flag_params=True, to prevent
        accidental side effects (e.g. an agent calls MCP with too many params). Object-PATCH
        semantics: config the object omits is preserved from the flag's current state, never
        reset to defaults.

        Routing the write through FeatureFlagSerializer honours the @approval_gate, so a
        policy-gated variant/rollout change raises ApprovalRequired. This runs OUTSIDE
        update_experiment's atomic block (see the caller) so that raise leaves the
        just-created pending ChangeRequest intact.
        """
        if not (experiment.is_draft or update_feature_flag_params):
            return
        # A rule-linked experiment never writes its flag. _validate_update_payload has refused the config.
        if experiment.is_rule_linked:
            return

        holdout = experiment.holdout
        if "holdout" in update_data:
            holdout = update_data["holdout"]

        if feature_flag_config:
            # Checked per branch, not once above: a draft PATCH that touches neither the flag
            # config nor the holdout falls through without writing the flag, and must not need
            # flag access to rename an experiment.
            self._assert_flag_access(feature_flag)
            config_filters = feature_flag_config.get("filters") or {}
            existing_filters = feature_flag.filters or {}

            config_variants = self._flag_config_variants(feature_flag_config)
            variants = config_variants if config_variants is not None else feature_flag.variants

            existing_groups = existing_filters.get("groups", [])
            groups = config_filters.get("groups")
            experiment_rollout_percentage = groups[0].get("rollout_percentage") if groups else None
            if experiment_rollout_percentage is not None and existing_groups:
                new_groups = [
                    {**existing_groups[0], "rollout_percentage": experiment_rollout_percentage},
                    *existing_groups[1:],
                ]
            else:
                new_groups = list(existing_groups)

            # `groups` and `multivariate` are normalized (only groups[0].rollout_percentage is
            # merged, and variants always resolve against the flag); every other validated filters
            # key is merged as-is over the flag's current filters, so nothing the serializer
            # accepted is silently dropped.
            new_filters = _apply_holdout(
                {
                    **existing_filters,
                    **{k: v for k, v in config_filters.items() if k not in ("groups", "multivariate")},
                    "groups": new_groups,
                    "multivariate": {"variants": variants or list(DEFAULT_VARIANTS)},
                },
                holdout,
            )

            flag_update_data: dict[str, Any] = {"filters": new_filters}
            if "ensure_experience_continuity" in feature_flag_config:
                flag_update_data["ensure_experience_continuity"] = feature_flag_config["ensure_experience_continuity"]

            update_flag(feature_flag, flag_update_data, team=self.team, user=self.user, request=context.get("request"))
        elif "holdout" in update_data:
            self._assert_flag_access(feature_flag)
            update_flag(
                feature_flag,
                {"filters": _apply_holdout(feature_flag.filters, holdout)},
                team=self.team,
                user=self.user,
                request=context.get("request"),
            )

    def _compute_changed_fields(
        self,
        experiment: Experiment,
        *,
        before_update: "Experiment | None",
        before_saved_metrics: frozenset[tuple[int, str]],
    ) -> list[str]:
        """The experiment fields that actually changed, sorted and deduped.

        Scalar/JSON fields come from the activity-log diff; the saved-metric M2M is diffed
        separately because that relation is excluded from it.
        """
        changed_fields = get_changed_fields_local(before_update, experiment) if before_update is not None else []
        if before_update is not None:
            # A restamp of the fingerprints alone, for example after the calculation key version changes, is no
            # metric change.
            for field_name in ("metrics", "metrics_secondary"):
                if _metric_list_view(getattr(before_update, field_name)) == _metric_list_view(
                    getattr(experiment, field_name)
                ):
                    changed_fields = [name for name in changed_fields if name != field_name]
        # Check if saved_metric assignment has changed
        if before_saved_metrics != self._saved_metric_signature(experiment):
            changed_fields = [*changed_fields, "saved_metrics"]
        return sorted(set(changed_fields))

    @staticmethod
    def _saved_metric_signature(experiment: Experiment) -> frozenset[tuple[int, str]]:
        """Identity of an experiment's shared-metric links: (saved_metric_id, type)."""
        return frozenset(
            (saved_metric_id, (metadata or {}).get("type", "primary"))
            for saved_metric_id, metadata in experiment.experimenttosavedmetric_set.values_list(
                "saved_metric_id", "metadata"
            )
        )

    def _report_experiment_updated(
        self,
        experiment: Experiment,
        *,
        changed_fields: list[str],
        request: Any | None = None,
        event_source: EventSource | None = None,
        deprecated_config_changed: bool = False,
    ) -> None:
        if request is None and event_source is None:
            return

        metadata = experiment.get_analytics_metadata()
        metadata["changed_fields"] = changed_fields
        if event_source is not None:
            metadata["source"] = event_source
        # Deprecation-bake telemetry: `_keys` counts who still writes flag config through `parameters`
        # (echoes included, the projection-reader proxy); `_changed` counts only writes that actually
        # moved flag config, the signal for flipping the copy-forward to reject. Request-only, matching
        # the create path.
        if request is not None:
            deprecated_keys = _deprecated_parameters_keys_in_request(request)
            if deprecated_keys:
                metadata["experiment_update_deprecated_parameters_keys"] = deprecated_keys
            metadata["experiment_update_deprecated_config_changed"] = deprecated_config_changed

        report_user_action(
            self.user,
            "experiment updated",
            metadata,
            team=experiment.team,
            request=request,
        )

    def _validate_update_payload(
        self,
        experiment: Experiment,
        update_data: dict,
        feature_flag: FeatureFlag,
        feature_flag_config: dict | None = None,
    ) -> None:
        """Validate update payload before any database mutations occur."""
        restoring = experiment.deleted and update_data.get("deleted") is False
        if restoring:
            assert_experiment_restorable(experiment)
            # Every flag write in this method runs before the restore reaches the database, so
            # the flag would still read as owned by nothing and the experiment approval policies
            # would not match it. Ordering the writes the other way would put the flag change
            # outside the approval gate it has to pass, so a restore carries nothing else.
            if feature_flag_config or any(update_data.get(field) is not None for field in ("start_date", "holdout")):
                raise ValidationError(
                    "Cannot restore an experiment and change its feature flag in one step. "
                    "Restore the experiment first, then make the other change."
                )

        if not experiment.deleted and update_data.get("deleted") is True:
            assert_experiment_deletable(experiment)

        if experiment.is_rule_linked:
            self._validate_rule_linked_update(experiment, update_data, feature_flag_config)

        # Launching a draft via PATCH (start_date) is an alternate launch path, so it must
        # run the same flag guards as the dedicated launch_experiment action: flag not
        # deleted, and a valid variant configuration.
        if experiment.is_draft and update_data.get("start_date") is not None:
            self._validate_flag_for_launch(experiment, feature_flag)

        # Check for legacy metrics first
        if experiment_has_legacy_metrics(experiment):
            allowed_fields = {"name", "description", "end_date", "deleted"}
            update_fields = set(update_data.keys())

            # `update_experiment` drops the flag key before it writes, so the key has no effect on a legacy experiment.
            update_fields.discard("feature_flag_key")

            disallowed_fields = update_fields - allowed_fields
            if disallowed_fields:
                raise ValidationError(
                    f"This experiment uses legacy metric formats and can only have its name, description, or end_date updated. "
                    f"Cannot update: {', '.join(sorted(disallowed_fields))}. "
                    f"To change these, migrate the experiment to the new experiments engine first: "
                    f"POST /api/projects/{experiment.team_id}/experiments/{experiment.id}/migrate "
                    f"(the experiment-migrate tool). It keeps this experiment and returns a new one."
                )

            # Validate end_date if present
            if "end_date" in update_data:
                self.validate_experiment_date_range(experiment.start_date, update_data["end_date"])

            # If only allowed fields are being updated, skip the rest of the validation
            return

        expected_keys = {
            "name",
            "description",
            "start_date",
            "end_date",
            "filters",
            "parameters",
            "running_time_calculation",
            "excluded_variants",
            "archived",
            "deleted",
            "secondary_metrics",
            "holdout",
            "exposure_criteria",
            "metrics",
            "metrics_secondary",
            "stats_config",
            "scheduling_config",
            "conclusion",
            "conclusion_comment",
            "primary_metrics_ordered_uuids",
            "secondary_metrics_ordered_uuids",
            "saved_metrics_ids",
            "only_count_matured_users",
            "repository",
        }
        extra_keys = set(update_data.keys()) - expected_keys

        if feature_flag.key == update_data.get("feature_flag_key"):
            extra_keys.discard("feature_flag_key")

        if extra_keys:
            raise ValidationError(f"Can't update keys: {', '.join(sorted(extra_keys))} on Experiment")

        self.validate_running_time_calculation(update_data.get("running_time_calculation"))
        self.validate_excluded_variants(update_data.get("excluded_variants"))

        if not experiment.is_draft:
            new_variants = self._flag_config_variants(feature_flag_config)
            if new_variants is not None:
                if len(new_variants) != len(feature_flag.variants):
                    raise ValidationError("Can't update feature_flag_variants on Experiment")
                for variant in new_variants:
                    if (
                        len([ff_variant for ff_variant in feature_flag.variants if ff_variant["key"] == variant["key"]])
                        != 1
                    ):
                        raise ValidationError("Can't update feature_flag_variants on Experiment")
            if "holdout" in update_data and update_data["holdout"] != experiment.holdout:
                raise ValidationError("Can't update holdout on running Experiment")

        properties = update_data.get("filters", {}).get("properties")
        if properties:
            raise ValidationError("Experiments do not support global filter properties")

    def _validate_rule_linked_update(
        self, experiment: Experiment, update_data: dict, feature_flag_config: dict | None
    ) -> None:
        """What an update of an experiment on a feature flag rule cannot do yet."""
        if feature_flag_config is not None:
            self._reject_rule_linked(experiment, "changing the flag config from the experiment")
        if update_data.get("holdout") is not None:
            raise ValidationError(
                "A shared holdout cannot apply to an experiment on a feature flag rule. "
                "Set the holdout on the rule instead."
            )
        if experiment.is_draft and update_data.get("start_date") is not None:
            # Only the launch action stores the rule snapshot that the results read.
            raise ValidationError(
                "An experiment on a feature flag rule starts with the launch action, not with a start date."
            )
        if experiment.is_launched and "start_date" in update_data and update_data["start_date"] is None:
            self._reject_rule_linked(
                experiment,
                "clearing the start date",
                instead="Create a new experiment on a new experiment rule instead.",
            )
        if "exposure_criteria" in update_data:
            criteria_error = rule_exposure_criteria_error(update_data["exposure_criteria"])
            if criteria_error is not None:
                raise ValidationError(criteria_error)

    # ------------------------------------------------------------------
    # Duplication
    # ------------------------------------------------------------------

    def clone_experiment(
        self,
        source_experiment: Experiment,
        *,
        target_team: Team | None = None,
        feature_flag_key: str | None = None,
        name: str | None = None,
        serializer_context: dict | None = None,
    ) -> Experiment:
        """Clone an experiment as a new draft, optionally into a different project.

        Warning: if feature_flag_key is None or matches the source experiment's
        flag key, the duplicate will reuse the same FeatureFlag instance. This
        means lifecycle operations on either experiment (pause, ship, etc.) will
        affect both. Callers should provide a unique feature_flag_key.
        """
        self._reject_rule_linked(
            source_experiment,
            "duplicating or copying it",
            instead="Create a new experiment on another experiment rule instead.",
        )
        target = target_team or self.team
        is_cross_project = target.id != self.team.id
        if feature_flag_key is None:
            feature_flag_key = source_experiment.feature_flag.key

        # `parameters` carries only the source's experiment-own keys — flag config lives on the
        # flag and is passed via feature_flag_config below.
        parameters = deepcopy(source_experiment.parameters) or {}

        # Variants, payloads, group aggregation, and experience continuity come from the source
        # experiment's feature flag (the source of truth), in the flag's own write shape.
        clone_variants = deepcopy(source_experiment.feature_flag.variants)

        # An existing flag in the target project wins — reuse its variants instead.
        # For cross-project clones we always check the target; for same-project
        # clones we only check when the key differs from the source flag.
        should_check_existing = is_cross_project or feature_flag_key != source_experiment.feature_flag.key
        service = ExperimentService(team=target, user=self.user) if is_cross_project else self
        if should_check_existing:
            existing_flag = FeatureFlag.objects.filter(key=feature_flag_key, team_id=target.id).first()
            if existing_flag:
                # The same adoption and access checks create_experiment applies, taken before the
                # variants are read so a flag this product cannot use surfaces as a validation error
                # here too, and a flag the user is denied stays a 403 rather than leaking its shape.
                assert_flag_available_for(existing_flag, product=FLAG_OWNER_EXPERIMENT)
                service._assert_flag_access(
                    existing_flag,
                    next_step="It can't be used for an experiment. Pick a different flag key, or ask someone with flag access.",
                )
                # The key is usually defaulted (source key) or slugified from the name, so a collision
                # with a flag that can't back an experiment must name the key, not the flag's variants.
                if experiment_eligibility_error(existing_flag.variants):
                    raise ValidationError(
                        f"A feature flag with key '{feature_flag_key}' already exists in the target project "
                        "and can't back an experiment. Choose a different feature flag key."
                    )
                clone_variants = deepcopy(existing_flag.variants)

        clone_filters: dict[str, Any] = {}
        if clone_variants:
            clone_filters["multivariate"] = {"variants": clone_variants}
        source_payloads = source_experiment.feature_flag.get_filters().get("payloads")
        if source_payloads:
            clone_filters["payloads"] = deepcopy(source_payloads)
        # Group index 0 is valid, so guard on `is not None`; dropping it would silently convert a
        # group-scoped experiment into a person-scoped one.
        source_group_type_index = source_experiment.feature_flag.aggregation_group_type_index
        if source_group_type_index is not None:
            clone_filters["aggregation_group_type_index"] = source_group_type_index
        # Inherit only the overall rollout percentage; without this the create path falls back to
        # DEFAULT_ROLLOUT_PERCENTAGE and a 20%-rolled-out experiment would clone to 100%.
        # Release-condition targeting (group properties, extra groups) intentionally does not clone:
        # the experiment input surface restricts groups to a single empty-properties entry and
        # _ensure_feature_flag only reads groups[0].rollout_percentage, so passing more through would
        # not survive flag creation anyway. Edit the flag directly to copy targeting.
        source_groups = source_experiment.feature_flag.get_filters().get("groups")
        if source_groups and source_groups[0].get("rollout_percentage") is not None:
            clone_filters["groups"] = [{"properties": [], "rollout_percentage": source_groups[0]["rollout_percentage"]}]
        feature_flag_config = {
            "filters": clone_filters,
            # bool() so a NULL continuity clones as off — the create path treats None as "unset" and
            # would substitute the target team's flags_persistence_default, changing SDK behavior.
            "ensure_experience_continuity": bool(source_experiment.feature_flag.ensure_experience_continuity),
        }

        cloned_exposure_criteria = source_experiment.exposure_criteria
        self.validate_experiment_exposure_criteria(cloned_exposure_criteria)
        self.validate_experiment_metrics(source_experiment.metrics)
        self.validate_experiment_metrics(source_experiment.metrics_secondary)

        if name:
            clone_name = name
        else:
            base_name = f"{source_experiment.name} (Copy)"
            clone_name = base_name
            counter = 1
            while Experiment.objects.for_team(target.id).not_deleted().filter(name=clone_name).exists():
                clone_name = f"{base_name} {counter}"
                counter += 1

        # Saved metrics are team-scoped — only copy for same-project clones.
        saved_metrics_data: list[dict] | None = None
        if not is_cross_project:
            saved_metrics_data = [
                {"id": link.saved_metric.id, "metadata": link.metadata}
                for link in source_experiment.experimenttosavedmetric_set.all()
            ] or None

        # Regenerate metric uuids so the clone has its own identity space — sharing
        # uuids with the source is a foot-gun for any code that uses uuid as a
        # metric identifier across experiments (recalculations, fingerprints).
        cloned_metrics, primary_remap = self._regenerate_all_metric_uuids(source_experiment.metrics)
        cloned_metrics_secondary, secondary_remap = self._regenerate_all_metric_uuids(
            source_experiment.metrics_secondary
        )
        cloned_primary_ordering = self._remap_ordering(source_experiment.primary_metrics_ordered_uuids, primary_remap)
        cloned_secondary_ordering = self._remap_ordering(
            source_experiment.secondary_metrics_ordered_uuids, secondary_remap
        )

        creation_mode: ExperimentCreationMode = "copy_to_project" if is_cross_project else "duplicate"
        return service.create_experiment(
            name=clone_name,
            feature_flag_key=feature_flag_key,
            description=source_experiment.description or "",
            type=source_experiment.type or "product",
            parameters=parameters,
            feature_flag_config=feature_flag_config,
            running_time_calculation=deepcopy(source_experiment.running_time_calculation),
            filters=source_experiment.filters,
            metrics=cloned_metrics,
            metrics_secondary=cloned_metrics_secondary,
            stats_config=source_experiment.stats_config,
            scheduling_config=source_experiment.scheduling_config,
            exposure_criteria=cloned_exposure_criteria,
            saved_metrics_ids=saved_metrics_data,
            primary_metrics_ordered_uuids=cloned_primary_ordering,
            secondary_metrics_ordered_uuids=cloned_secondary_ordering,
            only_count_matured_users=source_experiment.only_count_matured_users,
            serializer_context=serializer_context,
            # For duplicate we set allow_unknown_events since the goal here is to actually duplicate:
            allow_unknown_events=True,
            creation_mode=creation_mode,
        )

    def duplicate_experiment(
        self,
        source_experiment: Experiment,
        *,
        feature_flag_key: str | None = None,
        name: str | None = None,
        serializer_context: dict | None = None,
    ) -> Experiment:
        """Duplicate an experiment as a new draft."""
        return self.clone_experiment(
            source_experiment,
            feature_flag_key=feature_flag_key,
            name=name,
            serializer_context=serializer_context,
        )

    def copy_experiment_to_project(
        self,
        source_experiment: Experiment,
        target_team: Team,
        *,
        feature_flag_key: str | None = None,
        name: str | None = None,
        serializer_context: dict | None = None,
    ) -> Experiment:
        """Duplicate an experiment as a new draft in a different project."""
        return self.clone_experiment(
            source_experiment,
            target_team=target_team,
            feature_flag_key=feature_flag_key,
            name=name,
            serializer_context=serializer_context,
        )

    # ------------------------------------------------------------------
    # Exposure cohort
    # ------------------------------------------------------------------

    def create_exposure_cohort(
        self,
        experiment: Experiment,
        *,
        serializer_context: dict | None = None,
    ) -> Cohort:
        """Create an exposure cohort for the experiment."""
        # The cohort is built from the legacy exposure events, which a rule-linked experiment does not count.
        self._reject_rule_linked(experiment, "creating an exposure cohort", instead="")
        flag = getattr(experiment, "feature_flag", None)
        if not flag:
            raise ValidationError("Experiment does not have a feature flag")

        if not experiment.start_date:
            raise ValidationError("Experiment does not have a start date")

        if experiment.exposure_cohort:
            raise ValidationError("Experiment already has an exposure cohort")

        exposure_filter_data = (experiment.parameters or {}).get("custom_exposure_filter")
        entity = _first_legacy_filter_entity(exposure_filter_data) if exposure_filter_data else None

        target_entities: Sequence[int | str]
        target_entity_type = "events"
        target_filters = [
            {
                "key": "$feature_flag",
                "value": [flag.key],
                "operator": "exact",
                "type": "event",
            }
        ]

        if entity is not None and entity.get("id"):
            if entity["type"] == "actions":
                target_entity_type = "actions"
                try:
                    target_entities = [int(entity["id"])]
                except ValueError:
                    raise ValidationError("Invalid action ID")
            else:
                target_entities = exposure_event_names(str(entity["id"]))

            target_filters = [
                prop.to_dict()
                for prop in parse_property_group_data(entity.get("properties")).flat
                if prop.type in ("event", "feature", "element", "hogql")
            ]
        else:
            target_entities = exposure_event_names(resolve_default_exposure_event(experiment.start_date))

        context = serializer_context or self._build_serializer_context()
        # CohortSerializer expects "team" directly in context
        cohort_context = {**context, "team": self.team, ALLOW_HIDDEN_EVENT_CRITERIA_CONTEXT_KEY: True}

        cohort_serializer = CohortSerializer(
            data={
                "is_static": False,
                "name": f'Users exposed to experiment "{experiment.name}"',
                "is_calculating": True,
                "filters": {
                    "properties": {
                        "type": "OR",
                        "values": [
                            {
                                "type": "OR",
                                "values": [
                                    {
                                        "type": "behavioral",
                                        "value": "performed_event",
                                        "key": target_entity,
                                        "negation": False,
                                        "event_type": target_entity_type,
                                        "event_filters": target_filters,
                                        "explicit_datetime": experiment.start_date.isoformat(),
                                    }
                                    for target_entity in target_entities
                                ],
                            }
                        ],
                    }
                },
            },
            context=cohort_context,
        )

        cohort_serializer.is_valid(raise_exception=True)
        cohort = cohort_serializer.save()
        experiment.exposure_cohort = cohort
        experiment.save(update_fields=["exposure_cohort"])
        return cohort

    # ------------------------------------------------------------------
    # Experiment list/querying
    # ------------------------------------------------------------------

    def _experiments_matching_event(self, queryset: QuerySet[Experiment], event: str) -> list[int]:
        """Return PKs of experiments whose metrics reference the given event.

        Reads only the metric columns — no model hydration or prefetches, so the
        caller's prefetch-heavy queryset isn't materialized twice — and resolves
        every referenced action in a single batched query to avoid an N+1.
        """
        inline_metrics = list(queryset.values_list("pk", "metrics", "metrics_secondary"))
        pks = [pk for pk, _, _ in inline_metrics]

        saved_queries_by_experiment: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for experiment_id, query in ExperimentToSavedMetric.objects.filter(experiment_id__in=pks).values_list(
            "experiment_id", "saved_metric__query"
        ):
            if query:
                saved_queries_by_experiment[experiment_id].append(query)

        metric_groups: list[tuple[int, list[dict[str, Any]]]] = [
            (
                pk,
                [*(metrics or []), *(metrics_secondary or []), *saved_queries_by_experiment.get(pk, [])],
            )
            for pk, metrics, metrics_secondary in inline_metrics
        ]
        return filter_metric_group_ids_by_event(metric_groups, event, self.team)

    def filter_experiments_queryset(
        self,
        queryset: QuerySet[Experiment],
        *,
        action: str | None,
        query_params: Mapping[str, Any] | None = None,
        include_deleted: bool = False,
    ) -> QuerySet[Experiment]:
        """Apply experiment list/detail filtering and ordering rules.

        Deleted experiments stay out unless `include_deleted` is set.
        """
        query_params = query_params or {}

        if not include_deleted:
            queryset = queryset.exclude(deleted=True)

        if action == "list":
            status = query_params.get("status")
            if status:
                normalized_status = str(status).lower()
                if normalized_status == "complete":
                    normalized_status = ExperimentQueryStatus.STOPPED.value

                try:
                    status_enum = ExperimentQueryStatus(normalized_status)
                except ValueError:
                    status_enum = None

                if status_enum and status_enum != ExperimentQueryStatus.ALL:
                    launched_unfinished = Q(status=Experiment.Status.RUNNING) | Q(
                        status__isnull=True, start_date__isnull=False, end_date__isnull=True
                    )
                    # Frozen means EVERY release group is stamped (mirrors Experiment.is_exposure_frozen);
                    # JSONB containment only tests "some group", so require that no group lacks the stamp.
                    # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql
                    all_groups_stamped = RawSQL(
                        """EXISTS (
                            SELECT 1 FROM posthog_featureflag ff
                            WHERE ff.id = posthog_experiment.feature_flag_id
                              AND jsonb_typeof(ff.filters -> 'groups') = 'array'
                              AND jsonb_array_length(ff.filters -> 'groups') > 0
                              AND NOT EXISTS (
                                  SELECT 1 FROM jsonb_array_elements(ff.filters -> 'groups') AS grp
                                  WHERE NOT (grp @> jsonb_build_object(%s, true))
                              )
                        )""",
                        [EXPOSURE_FROZEN_GROUP_KEY],
                        output_field=BooleanField(),
                    )
                    queryset = queryset.annotate(_all_groups_stamped=all_groups_stamped)
                    exposure_frozen = Q(_all_groups_stamped=True)

                    if status_enum == ExperimentQueryStatus.DRAFT:
                        queryset = queryset.filter(
                            Q(status=Experiment.Status.DRAFT) | Q(status__isnull=True, start_date__isnull=True)
                        )
                    elif status_enum == ExperimentQueryStatus.RUNNING:
                        queryset = queryset.filter(
                            Q(feature_flag__active=True) & launched_unfinished & ~exposure_frozen
                        )
                    elif status_enum == ExperimentQueryStatus.PAUSED:
                        # Paused takes precedence over frozen (same as Experiment.is_exposure_frozen):
                        # a deactivated flag serves no one, freeze stamps or not.
                        queryset = queryset.filter(Q(feature_flag__active=False) & launched_unfinished)
                    elif status_enum == ExperimentQueryStatus.EXPOSURE_FROZEN:
                        queryset = queryset.filter(Q(feature_flag__active=True) & launched_unfinished & exposure_frozen)
                    elif status_enum == ExperimentQueryStatus.STOPPED:
                        queryset = queryset.filter(
                            Q(status=Experiment.Status.STOPPED) | Q(status__isnull=True, end_date__isnull=False)
                        )

            created_by_id = query_params.get("created_by_id")
            if created_by_id:
                user_ids = parse_created_by_ids(created_by_id)
                if user_ids:
                    queryset = queryset.filter(created_by_id__in=user_ids)

            archived = query_params.get("archived")
            if archived is not None:
                archived_bool = str(archived).lower() == "true"
                queryset = queryset.filter(archived=archived_bool)
            else:
                queryset = queryset.filter(archived=False)

            feature_flag_ids = parse_id_list(query_params.get("feature_flag_ids"), name="feature_flag_ids", parse=int)
            if feature_flag_ids is not None:
                queryset = queryset.filter(feature_flag_id__in=feature_flag_ids)

            feature_flag_id = query_params.get("feature_flag_id")
            if feature_flag_id:
                try:
                    queryset = queryset.filter(feature_flag_id=int(feature_flag_id))
                except ValueError:
                    raise ValidationError("feature_flag_id must be an integer")

            prompt_name = query_params.get("prompt_name")
            if prompt_name:
                queryset = queryset.filter(parameters__prompt_metadata__name=prompt_name)

            event = query_params.get("event")
            if event:
                # Event references live deep in the metrics JSON, so filter in Python and
                # narrow the queryset by primary key to preserve ordering and pagination.
                queryset = queryset.filter(pk__in=self._experiments_matching_event(queryset, event))

            tags = parse_tag_names(query_params.get("tags"))
            if tags:
                # Filter by ID subquery instead of join + .distinct(): the list queryset joins six
                # tables (including jsonb columns), so SELECT DISTINCT over it dedupes every column.
                experiments_with_tags = (
                    Experiment.objects.in_project(self.team.project_id)
                    .filter(tagged_items__tag__name__in=tags)
                    .values("pk")
                )
                queryset = queryset.filter(pk__in=experiments_with_tags)

            excluded_tags = parse_tag_names(query_params.get("excluded_tags"))
            if excluded_tags:
                # Exclude by ID subquery so an experiment carrying both an excluded and a
                # non-excluded tag is still reliably filtered out.
                experiments_with_excluded_tags = (
                    Experiment.objects.in_project(self.team.project_id)
                    .filter(tagged_items__tag__name__in=excluded_tags)
                    .values("pk")
                )
                queryset = queryset.exclude(pk__in=experiments_with_excluded_tags)

        search = query_params.get("search")
        if search:
            queryset = queryset.filter(Q(name__icontains=search) | Q(feature_flag__key__icontains=search))

        order = query_params.get("order")
        if order:
            order_value = str(order)
            if order_value not in self.EXPERIMENT_ORDER_ALLOWLIST:
                raise ValidationError(f"Invalid order field: '{order_value}'")
            if order_value in ["duration", "-duration"]:
                queryset = queryset.annotate(
                    computed_duration=Case(
                        When(start_date__isnull=True, then=Value(None)),
                        When(end_date__isnull=False, then=F("end_date") - F("start_date")),
                        default=Now() - F("start_date"),
                    )
                )
                queryset = queryset.order_by(f"{'-' if order_value.startswith('-') else ''}computed_duration")
            elif order_value in ["status", "-status"]:
                queryset = queryset.annotate(
                    status_sort_key=Case(
                        When(start_date__isnull=True, then=Value(0)),
                        When(end_date__isnull=True, then=Value(1)),
                        default=Value(2),
                    )
                )
                if order_value.startswith("-"):
                    queryset = queryset.order_by(F("status_sort_key").desc())
                else:
                    queryset = queryset.order_by(F("status_sort_key").asc())
            elif order_value in ["created_by", "-created_by"]:
                # Match the frontend column's `first_name || email` sorter — treat an
                # empty `first_name` as missing and fall back to `email`, so users with
                # a blank first name aren't bunched at one end of the list.
                prefix = "-" if order_value.startswith("-") else ""
                queryset = queryset.annotate(
                    created_by_display=Coalesce(
                        NullIf(F("created_by__first_name"), Value("")),
                        F("created_by__email"),
                        # first_name is a CharField and email an EmailField; Django refuses to
                        # infer a type across the two, so set it explicitly.
                        output_field=CharField(),
                    )
                ).order_by(f"{prefix}created_by_display")
            elif order_value in ["conclusion", "-conclusion"]:
                # Match the frontend column's rank order: won → lost → inconclusive →
                # stopped_early → invalid, experiments without a conclusion last.
                prefix = "-" if order_value.startswith("-") else ""
                queryset = queryset.annotate(
                    conclusion_sort_key=Case(
                        When(conclusion="won", then=Value(1)),
                        When(conclusion="lost", then=Value(2)),
                        When(conclusion="inconclusive", then=Value(3)),
                        When(conclusion="stopped_early", then=Value(4)),
                        When(conclusion="invalid", then=Value(5)),
                        default=Value(6),
                    )
                ).order_by(f"{prefix}conclusion_sort_key")
            else:
                queryset = queryset.order_by(order_value)
        else:
            queryset = queryset.order_by("-created_at")

        return queryset

    # ------------------------------------------------------------------
    # Timeseries
    # ------------------------------------------------------------------

    def get_timeseries_results(self, experiment: Experiment, *, metric_uuid: str) -> dict:
        """Retrieve timeseries results for an experiment-metric combination.

        The calculation key comes from the metric's current calculation config, never from the client, so the chart
        shows the rows of the current settings. `MetricResultStore.timeseries` says which row a day without such a row
        shows.
        """
        project_tz = ZoneInfo(experiment.team.timezone) if experiment.team.timezone else ZoneInfo("UTC")

        if not experiment.start_date:
            raise ValidationError("Experiment has not been started yet")
        start_date = experiment.start_date.date()
        end_date = experiment.end_date.date() if experiment.end_date else date.today()

        experiment_dates: list[date] = []
        current_date = start_date
        while current_date <= end_date:
            experiment_dates.append(current_date)
            current_date += timedelta(days=1)

        timeseries: dict[str, Any | None] = {}
        errors: dict[str, str] = {}
        for experiment_date in experiment_dates:
            timeseries[experiment_date.isoformat()] = None

        # A metric that no longer resolves on the experiment has no key, so it reads as a series with no rows.
        calculation_config = get_metric_calculation_config(experiment, metric_uuid)
        stored = (
            MetricResultStore(experiment_id=experiment.id).timeseries(calculation_config, timezone=project_tz)
            if calculation_config is not None
            else DailyTimeseries(by_day={}, earliest=None, latest=None)
        )

        completed_count = 0
        failed_count = 0
        pending_count = 0
        no_record_count = 0
        latest_completed_at = None

        for experiment_date in experiment_dates:
            date_key = experiment_date.isoformat()

            if experiment_date in stored.by_day:
                metric_result = stored.by_day[experiment_date]

                if metric_result.status == "completed":
                    timeseries[date_key] = strip_step_sessions(metric_result.result)
                    completed_count += 1
                elif metric_result.status == "failed":
                    if metric_result.error_message:
                        errors[date_key] = metric_result.error_message
                    failed_count += 1
                elif metric_result.status == "pending":
                    pending_count += 1

                if metric_result.completed_at:
                    if latest_completed_at is None or metric_result.completed_at > latest_completed_at:
                        latest_completed_at = metric_result.completed_at
            else:
                no_record_count += 1

        total_experiment_days = len(experiment_dates)
        calculated_days = completed_count + failed_count + pending_count

        if calculated_days == 0:
            overall_status = "pending"
        elif completed_count == 0 and failed_count > 0:
            overall_status = "failed"
        elif completed_count == total_experiment_days:
            overall_status = "completed"
        else:
            overall_status = "partial"

        active_recalculation = (
            self._active_timeseries_backfill(experiment, metric_uuid) if calculation_config is not None else None
        )

        response = {
            "experiment_id": experiment.id,
            "metric_uuid": metric_uuid,
            "status": overall_status,
            "timeseries": timeseries,
            "configuration_by_day": {day.isoformat(): status for day, status in stored.configuration_by_day.items()},
            "errors": errors if errors else None,
            "computed_at": latest_completed_at.isoformat() if latest_completed_at else None,
            "created_at": stored.earliest.created_at.isoformat()
            if stored.earliest
            else experiment.created_at.isoformat(),
            "updated_at": stored.latest.updated_at.isoformat() if stored.latest else experiment.updated_at.isoformat(),
            "recalculation_status": active_recalculation.status if active_recalculation else None,
            "recalculation_created_at": active_recalculation.created_at.isoformat() if active_recalculation else None,
        }
        metric_definition = find_metric_dict(experiment, metric_uuid) or {}
        response["formatted_results"] = ExperimentTimeseriesFormatter(
            MetricTimeseries.from_stored(
                status=overall_status,
                timeseries=timeseries,
                is_quantile=metric_definition.get("metric_type") == "quantile",
            )
        ).format()
        return response

    def request_timeseries_recalculation(self, experiment: Experiment, *, metric_uuid: str) -> dict:
        """Create an idempotent recalculation request for experiment timeseries data.

        The backfill computes the metric's current definition and files the days under its calculation key, both
        from the experiment, so the chart finds them.
        """
        if not experiment.is_launched:
            raise ValidationError("Cannot recalculate timeseries for experiment that hasn't started")

        calculation_config = get_metric_calculation_config(experiment, metric_uuid)
        if calculation_config is None:
            raise ValidationError(
                "This metric is not on the experiment, or it uses an older metric format that has no daily results. "
                "Pick a metric from the experiment's metrics."
            )
        metric = calculation_config.definition
        fingerprint = calculation_config.calculation_key()

        # The backfill runs this metric without a user, so the caller's warehouse access is checked here.
        validate_warehouse_metrics([metric], team=self.team, user=self.user)

        with transaction.atomic():
            # Serialize supersession with each backfill's status check and result write.
            Experiment.objects.on_exact_team(self.team.id).select_for_update(no_key=True).filter(
                id=experiment.id
            ).exists()
            # A failed backfill can still start again on a Temporal retry. The active or new backfill replaces it, so
            # a retry must not run beside it or recompute the days again.
            ExperimentTimeseriesRecalculation.objects.filter(
                experiment=experiment,
                metric__uuid=calculation_config.metric_id,
                status=ExperimentTimeseriesRecalculation.Status.FAILED,
            ).update(status=ExperimentTimeseriesRecalculation.Status.CANCELED)
            existing_recalculation = self._active_timeseries_backfill(experiment, calculation_config.metric_id)

            if existing_recalculation and existing_recalculation.fingerprint != fingerprint:
                existing_recalculation.status = ExperimentTimeseriesRecalculation.Status.CANCELED
                existing_recalculation.save(update_fields=["status"])
                existing_recalculation = None

            if existing_recalculation:
                return {
                    "id": existing_recalculation.id,
                    "experiment_id": experiment.id,
                    "metric_uuid": existing_recalculation.metric.get("uuid"),
                    "fingerprint": existing_recalculation.fingerprint,
                    "status": existing_recalculation.status,
                    "created_at": existing_recalculation.created_at.isoformat(),
                    "is_existing": True,
                }

            MetricResultStore(experiment_id=experiment.id).delete_daily_points(
                calculation_config.metric_id, fingerprint
            )

            recalculation_request = ExperimentTimeseriesRecalculation.objects.create(
                team=experiment.team,
                experiment=experiment,
                metric=metric,
                fingerprint=fingerprint,
                status=ExperimentTimeseriesRecalculation.Status.PENDING,
            )

        return {
            "id": recalculation_request.id,
            "experiment_id": experiment.id,
            "metric_uuid": metric.get("uuid"),
            "fingerprint": fingerprint,
            "status": recalculation_request.status,
            "created_at": recalculation_request.created_at.isoformat(),
            "is_existing": False,
        }

    @staticmethod
    def _active_timeseries_backfill(
        experiment: Experiment, metric_uuid: str
    ) -> ExperimentTimeseriesRecalculation | None:
        """The pending or running backfill of the metric with this uuid, under any key.

        A different key must be canceled before its replacement starts. Workers check this status under the
        experiment lock before writing, so a superseded query cannot overwrite the replacement's results.
        """
        return (
            ExperimentTimeseriesRecalculation.objects.filter(
                experiment=experiment,
                metric__uuid=metric_uuid,
                status__in=[
                    ExperimentTimeseriesRecalculation.Status.PENDING,
                    ExperimentTimeseriesRecalculation.Status.IN_PROGRESS,
                ],
            )
            .order_by("-created_at")
            .first()
        )

    # ------------------------------------------------------------------
    # Velocity stats
    # ------------------------------------------------------------------

    def get_velocity_stats(self) -> ExperimentVelocityStats:
        """Get experimentation velocity statistics."""
        team_tz = ZoneInfo(self.team.timezone) if self.team.timezone else ZoneInfo("UTC")
        today = datetime.now(team_tz).date()

        last_30d_start = today - timedelta(days=30)
        previous_30d_start = today - timedelta(days=60)
        previous_30d_end = last_30d_start

        base_queryset = Experiment.objects.on_exact_team(self.team.id).not_deleted().filter(archived=False)

        launched_last_30d = base_queryset.filter(
            start_date__gte=last_30d_start, start_date__lt=today + timedelta(days=1)
        ).count()

        launched_previous_30d = base_queryset.filter(
            start_date__gte=previous_30d_start, start_date__lt=previous_30d_end
        ).count()

        if launched_previous_30d == 0:
            percent_change = 100.0 if launched_last_30d > 0 else 0.0
        else:
            percent_change = ((launched_last_30d - launched_previous_30d) / launched_previous_30d) * 100

        active_experiments = base_queryset.filter(start_date__isnull=False, end_date__isnull=True).count()

        completed_last_30d = base_queryset.filter(
            end_date__gte=last_30d_start, end_date__lt=today + timedelta(days=1)
        ).count()

        return ExperimentVelocityStats(
            launched_last_30d=launched_last_30d,
            launched_previous_30d=launched_previous_30d,
            percent_change=round(percent_change, 1),
            active_experiments=active_experiments,
            completed_last_30d=completed_last_30d,
        )

    def _build_serializer_context(self) -> dict:
        """Build minimal DRF serializer context for internal service use."""
        return {
            "request": ServiceRequest(self.user),
            "team_id": self.team.id,
            "project_id": self.team.project_id,
            "get_team": lambda: self.team,
            "get_organization": lambda: self.team.organization,
        }
