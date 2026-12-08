from __future__ import annotations

import re
import copy
import json
import math
import logging
import builtins
import functools
import collections
from collections.abc import (
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Set as AbstractSet,
)
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NoReturn, Optional, cast

from django.conf import settings
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import IntegrityError, OperationalError, router, transaction
from django.db.models import Count, Prefetch, Q, QuerySet, deletion
from django.http.request import RawPostDataException

import grpc
import requests
import structlog
import posthoganalytics
from cryptography.fernet import InvalidToken
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    PolymorphicProxySerializer,
    extend_schema_field,
)
from prometheus_client import Counter
from psycopg.errors import DeadlockDetected
from rest_framework import exceptions, request, serializers, status, viewsets
from rest_framework.exceptions import ErrorDetail
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.settings import api_settings

from posthog.schema import ProductKey

from posthog.api.cohort import CohortSerializer, cohort_label
from posthog.api.documentation import FeatureFlagFiltersSchemaSerializer, extend_schema
from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.services.flags_service import RETRYABLE_FLAGS_SERVICE_EXCEPTIONS, get_flags_from_service
from posthog.api.shared import UserBasicSerializer
from posthog.api.tagged_item import (
    TaggedItemSerializerMixin,
    TaggedItemViewSetMixin,
    current_tag_names,
    normalize_tag_names,
    resolve_bulk_tags,
)
from posthog.api.utils import (
    MAX_LISTED_IDS,
    ClassicBehaviorBooleanFieldSerializer,
    ErrorResponseSerializer,
    ServiceRequest,
    action,
    parse_id_list,
)
from posthog.auth import (
    IDJagAccessTokenAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    ProjectSecretAPIKeyAuthentication,
    WorkloadAccessTokenAuthentication,
)
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.constants import FlagRequestType
from posthog.dataclasses import frozen
from posthog.event_usage import get_event_source, report_team_action, report_user_action
from posthog.exceptions import Conflict, first_error_message
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.ip_restrictions import ip_restrictions_exempt_for_secret_keys
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, load_activity, log_activity
from posthog.models.activity_logging.activity_page import ActivityLogPaginatedResponseSerializer, activity_page_response
from posthog.models.activity_logging.model_activity import ImpersonatedContext
from posthog.models.person.point_in_time_properties import (
    build_person_properties_at_time,
    get_person_and_distinct_ids_for_identifier,
)
from posthog.models.property import Property
from posthog.models.tag import tagify_filter
from posthog.permissions import credential_admits_team, get_authenticator_scopes, is_service_auth, request_subject
from posthog.ph_client import feature_enabled_or_false
from posthog.rate_limit import (
    ClickHouseBurstRateThrottle,
    ClickHouseSustainedRateThrottle,
    PersonalOrProjectSecretApiKeyRateThrottle,
    ProjectSecretApiKeyTeamRateThrottle,
)
from posthog.settings.feature_flags import REMOTE_CONFIG_RATE_LIMITS
from posthog.utils import is_valid_regex, str_to_bool
from posthog.views import format_bytes

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    property_key_overlaps_restriction,
    redact_restricted_properties,
    split_restricted_property_names,
)
from products.access_control.backend.facade.contracts import RestrictedPropertyNames, UserNotOrganizationMemberError
from products.access_control.backend.facade.list_access import list_access_filter
from products.access_control.backend.facade.user_access_control import ListAccessFilter
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.approvals.backend.decorators import approval_gate
from products.approvals.backend.models import ApprovalPolicy
from products.approvals.backend.ownership import scope_by_owner_enabled
from products.approvals.backend.policies import lock_approval_policies
from products.approvals.backend.presentation.mixins import ApprovalHandlingMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.resources import resource_for_object
from products.cohorts.backend.models.cohort import Cohort, CohortType
from products.cohorts.backend.models.util import cohorts_evaluated_for_flags
from products.dashboards.backend.facade import api as dashboards_api
from products.experiments.backend.facade.contracts import LinkedExperiment
from products.feature_flags.backend.api.code_analysis import FeatureFlagCodeAnalysisMixin
from products.feature_flags.backend.api.filters_schema import (
    FEATURE_FLAG_OPERATOR_ALIASES,
    FEATURE_FLAG_PROPERTY_TYPES,
    FEATURE_FLAG_SUPPORTED_OPERATORS,
    FLAG_ID_CONTEXT_KEY,
    I32_MAX,
    I32_MIN,
    I64_MAX,
    I64_MIN,
    LEGACY_UNKNOWN_FILTER_KEYS,
    PRESERVE_UNKNOWN_KEYS_CONTEXT_KEY,
    FeatureFlagFiltersSerializer,
    FinitePercentageField,
    FlagPropertySerializer,
    PropertyKeyField,
)
from products.feature_flags.backend.api.remote_config_shadow import shadow_compare_remote_config
from products.feature_flags.backend.dependency_formats import (
    DependencyConfigFormatError,
    dependency_ids as flag_dependency_ids,
    dependency_references as flag_dependency_references,
    parse_flag_reference,
    validate_dependency_formats,
)
from products.feature_flags.backend.encrypted_flag_payloads import (
    REDACTED_PAYLOAD_VALUE,
    apply_approved_encrypted_payloads,
    encrypt_flag_payloads,
    get_decrypted_flag_payloads_protected,
    restore_redacted_flag_payloads,
)
from products.feature_flags.backend.exposure_change import (
    ExposureChange,
    ExposureDirection,
    FlagExposureConfig,
    classify_exposure_change,
)
from products.feature_flags.backend.facade import (
    config_writes,
    edits as flag_edits,
    filters as flag_filters,
)
from products.feature_flags.backend.facade.config import (
    ConfigFormatError,
    ConfigV1,
    UnsupportedConfig,
    decode_config,
    detect_config_format,
    require_v1_config,
)
from products.feature_flags.backend.facade.config_validation import (
    ConfigValidationError,
    ValidationLimits,
    canonical_value,
)
from products.feature_flags.backend.facade.enums import (
    VERSION_RESTORE_JOB_TYPE,
    FeatureFlagReplicaStatus,
    FeatureFlagReplicatedPart,
)
from products.feature_flags.backend.facade.references import InvalidIds, references
from products.feature_flags.backend.facade.replication import (
    CONFIG_VERSION_BLOCKER,
    REPLICATION_UNAVAILABLE_ERROR,
    apply_source_save,
    check_can_sync,
    detach_replicas_of_sources,
    enqueue_sync,
    plan_source_save,
    replica_source,
    replica_sources_by_id,
    replication_enabled,
    replication_preview,
    replication_targets,
    replication_targets_by_flag,
)
from products.feature_flags.backend.facade.replication_contracts import SourceSave, SourceSavePlan
from products.feature_flags.backend.filters_validation import collect_cross_field_violations, flatten_structural_errors
from products.feature_flags.backend.flag_analytics import (
    increment_local_evaluation_request_counts,
    increment_request_count,
)
from products.feature_flags.backend.flag_description import FlagDescription, describe_flag
from products.feature_flags.backend.flag_limits import get_max_feature_flags_for_team
from products.feature_flags.backend.flag_status import (
    STALE_ACTIVE_PARAM_DESCRIPTION,
    FeatureFlagStatusChecker,
    exclude_archived_unless_requested,
    filter_flags_by_active_param,
    jsonb_array_or_empty,
)
from products.feature_flags.backend.flag_version_sync import dependent_flag_ids
from products.feature_flags.backend.models.evaluation_context import normalize_context_names
from products.feature_flags.backend.models.feature_flag import (
    FeatureFlag,
    FeatureFlagDashboards,
    build_scheduled_change_serializer_data,
)
from products.feature_flags.backend.models.team_feature_flag_policy_config import team_requires_flag_tags
from products.feature_flags.backend.presentation.replication_links import (
    PROJECT_NOT_FOUND_ERROR,
    can_view_linked_project,
)
from products.feature_flags.backend.realtime_targeting import is_realtime_cohort_flag_targeting_enabled
from products.feature_flags.backend.reserved_variant_keys import (
    reserved_variant_key,
    reserved_variant_key_message,
    variant_keys,
)
from products.feature_flags.backend.rollback_reason import RollbackReason, RollbackReasonContext
from products.feature_flags.backend.session_recording_links import (
    REPLAY_GATE_DELETE_ERROR,
    ReplayFlagGates,
    replay_gated_flags,
    teams_gating_replay_on_flag,
)
from products.feature_flags.backend.types import PropertyFilterType
from products.feature_flags.backend.usage_dashboard import update_feature_flag_dashboard
from products.feature_flags.backend.user_blast_radius import (
    blast_radius_data_scopes,
    get_person_blast_radius_v2,
    get_user_blast_radius,
    iter_raw_condition_properties,
    use_blast_radius_query_v2,
)
from products.feature_flags.backend.version_history import (
    VersionHistoryIncomplete,
    VersionNotFound,
    build_restore_write,
    reconstruct_flag_at_timestamp,
    reconstruct_flag_at_version,
)
from products.product_tours.backend.models import ProductTour
from products.surveys.backend.models import Survey

if TYPE_CHECKING:
    from pydantic import JsonValue


logger = logging.getLogger(__name__)
# Dedicated logger name (not `__name__`) so the underlying stdlib logger is created
# *after* Django applies `disable_existing_loggers: True`. Using `__name__` here
# results in a disabled logger because `posthog.api.feature_flag` is loaded during
# Django startup. Remove this logger together with the helper once the scope is enforced.
scope_audit_logger = structlog.get_logger("posthog.feature_flag_scope_audit")
# Dedicated name for the same startup-ordering reason as scope_audit_logger above. Emits
# the violations that would have been 400s while the #50084 enforcement kill switch is off.
filters_enforcement_logger = structlog.get_logger("posthog.feature_flag_filters_enforcement")

# DRF error messages echo caller-controlled input (a ChoiceField repeats the rejected value)
# and bodies up to 20MB reach validation before the filter-size check runs, so an unbounded
# log line is one PATCH away. The bake depends on these logs staying countable.
MAX_LOGGED_ENFORCEMENT_ERRORS = 20
MAX_LOGGED_ENFORCEMENT_ERROR_CHARS = 300

# Rollout observability for #50084 enforcement. Writes counted once per flag write that
# carries `filters`; `bypassed` is the series to watch during the log-only window (would
# have been rejected with enforcement on). Labels are bounded: rule ids come from the
# fixed rule set in filters_validation.py / flatten_structural_errors.
FLAG_FILTERS_WRITE_COUNTER = Counter(
    "posthog_feature_flag_filters_write_total",
    "Feature flag writes carrying filters, by validation outcome",
    labelnames=["operation", "outcome", "source"],
)

FLAG_FILTERS_VIOLATION_COUNTER = Counter(
    "posthog_feature_flag_filters_violation_total",
    "Filters validation violations, by tier, rule and write source",
    labelnames=["stage", "rule", "operation", "source"],
)


def _flag_write_source(request: Any) -> str:
    """Coarse write-source attribution for metrics. Never returns unbounded values."""
    if request is None:
        return "internal"
    # ServiceRequest declares a system write and carries no authenticator, so the checks
    # below would read it as an unidentified caller.
    if getattr(request, "is_system", False):
        return "internal"
    # PostHog AI builds its own request shim with no authenticator, so without this it lands
    # in the same bucket as a caller we failed to identify.
    if getattr(request, "is_posthog_ai", False):
        return "posthog_ai"
    headers = getattr(request, "headers", None) or {}
    if headers.get("x-posthog-mcp-user-agent") or "posthog-mcp" in (headers.get("User-Agent") or ""):
        return "mcp"
    authenticator = getattr(request, "successful_authenticator", None)
    auth_class = type(authenticator).__name__ if authenticator is not None else ""
    if auth_class == "SessionAuthentication":
        return "ui"
    if auth_class in (
        "PersonalAPIKeyAuthentication",
        "ProjectSecretAPIKeyAuthentication",
        "OAuthAccessTokenAuthentication",
    ):
        return "api"
    return "other"


def _count_filters_write(operation: str, outcome: str, request: Any) -> None:
    FLAG_FILTERS_WRITE_COUNTER.labels(operation=operation, outcome=outcome, source=_flag_write_source(request)).inc()


def _count_filters_violations(stage: str, operation: str, rule_ids: Iterable[str | None], source: str) -> None:
    for rule_id in rule_ids:
        FLAG_FILTERS_VIOLATION_COUNTER.labels(
            stage=stage, rule=rule_id or "unknown", operation=operation, source=source
        ).inc()


def _mark_filters_bypassed(serializer: serializers.Serializer) -> None:
    root = serializer.root if serializer.root is not None else serializer
    root._filters_bypassed = True  # type: ignore[attr-defined]


def _mark_filters_enforced_rejection(serializer: serializers.Serializer) -> None:
    """Marks a rejection as coming from a switch-gated tier, so the counter can tell it apart
    from the checks that rejected long before enforcement (cohort existence, circular
    dependencies, regex, size cap, the serde guard). Without the split,
    the rejected series is dominated by those and says nothing about the flip's impact."""
    root = serializer.root if serializer.root is not None else serializer
    root._filters_enforced_rejection = True  # type: ignore[attr-defined]


def _count_filters_write_success(serializer: serializers.Serializer, operation: str, request: Any) -> None:
    root = serializer.root if serializer.root is not None else serializer
    outcome = "bypassed" if getattr(root, "_filters_bypassed", False) else "accepted"
    _count_filters_write(operation, outcome, request)


def _cache_json_body(request: request.Request) -> None:
    """Read the raw bytes before DRF consumes the stream, so validation can check them for duplicate keys."""
    if request.content_type.startswith("application/json"):
        _ = request.body


def _mirror_stored_fields(source: FeatureFlag, target: FeatureFlag) -> None:
    """Bring a stale copy of a flag up to date with the row that was just written."""
    for field in source._meta.concrete_fields:
        setattr(target, field.attname, getattr(source, field.attname))


def _describe_for_launch_check(flag: FeatureFlag) -> FlagDescription | None:
    try:
        return describe_flag(flag)
    except Exception as error:
        capture_exception(error)
        return None


def _send_launch_check(team: Team, properties: dict[str, Any]) -> None:
    with posthoganalytics.new_context(fresh=True, capture_exceptions=False):
        report_team_action(team, "feature flag targeting changed", properties)


_NO_STORED_VALUE = object()


def _stale_check_comparable(field: str, value: object) -> object:
    """The form in which the stale-write check compares a submitted, original, or stored value of ``field``.

    Tags, evaluation contexts and dashboard links are sets, so a reordered list is not a change. Tag and
    context names are compared the way they are stored, so a change of case alone is not a change either.
    ``original_flag`` is client JSON, so a value of another type is returned unchanged and compares unequal.
    """
    if not isinstance(value, list):
        return value
    if field == "tags":
        return normalize_tag_names([tag for tag in value if isinstance(tag, str)])
    if field == "evaluation_contexts":
        return normalize_context_names(value)
    if field == "analytics_dashboards":
        return {str(dashboard_id) for dashboard_id in value}
    return value


def _is_stale_save(sent_version: Any, stored_version: int | None) -> bool:
    """Whether the client sent a version that no longer matches the stored one. A null stored version reads as 0."""
    return sent_version != -1 and sent_version != (stored_version or 0)


def _unchanged_from_original(field: str, value: object, original_flag: dict) -> bool:
    return field in original_flag and _stale_check_comparable(field, value) == _stale_check_comparable(
        field, original_flag[field]
    )


def _stored_value_for_stale_check(instance: FeatureFlag, field: str) -> object:
    """The stored value of ``field`` as the serializer reads it, or ``_NO_STORED_VALUE``.

    Tags, evaluation contexts and dashboard links live in other tables, so they come back as lists. Any other
    field must be a column of the flag row, because only a column holds a value to compare. A write-only
    serializer field has no stored value.
    """
    if field == "tags":
        return list(current_tag_names(instance))
    if field == "evaluation_contexts":
        return list(instance.flag_evaluation_contexts.values_list("evaluation_context__name", flat=True))
    if field == "analytics_dashboards":
        return list(instance.analytics_dashboards.values_list("id", flat=True))
    if field not in {model_field.name for model_field in FeatureFlag._meta.concrete_fields}:
        return _NO_STORED_VALUE
    return getattr(instance, field)


def _carry_loaded_state(source: FeatureFlag, target: FeatureFlag) -> None:
    """Move what a pre-lock read already loaded onto the row read under the row lock.

    The locked row is a bare `get()`, so it carries none of the prefetches, annotations and
    select_related caches `safely_get_queryset` attaches, and none of the per-save context a
    caller attached to the instance it handed the serializer. Both objects are the same flag,
    so writing and returning the locked one without them only makes the activity-log receiver
    and the response serializer re-query what the request has already read.

    Stored field values are left alone. They are the reason the locked row is read at all.
    """
    target._state.fields_cache.update(source._state.fields_cache)
    stored_fields = {field.attname for field in source._meta.concrete_fields}
    for attr, value in source.__dict__.items():
        if attr in stored_fields or attr == "_state":
            continue
        target.__dict__.setdefault(attr, value)


BEHAVIOURAL_COHORT_FOUND_ERROR_CODE = "behavioral_cohort_found"
REALTIME_COHORT_NOT_READY_ERROR_CODE = "realtime_cohort_not_ready"

# Gates enforcement of `feature_flag:write` on cross-resource flag mutations
# (Survey / Early Access Feature endpoints). Kept off during the migration grace
# period so we can notify affected customers before flipping it on per-org, then
# to 100%. Remove the gate and make enforcement unconditional once fully rolled out.
ENFORCE_FEATURE_FLAG_WRITE_SCOPE_FLAG = "enforce-feature-flag-write-scope-cross-resource"

ENCRYPTED_VERSION_HISTORY_UNAVAILABLE = "Version history is not available for flags with encrypted payloads."
ENCRYPTED_HISTORICAL_EVALUATION_UNAVAILABLE = (
    "Historical evaluation is not available for flags with encrypted payloads."
)
TOMBSTONED_KEY_REUSED_UNAVAILABLE = (
    "Historical evaluation is not available for this flag. Deleting it renamed its key, "
    "and a newer flag now uses the original key, so the original bucketing can't be reproduced."
)

# What a config version 2 write may change, in request-field names; everything else stays unsupported
# until the task that owns it lands. Disabling and soft-deleting are incident controls and need no admission.
V2_SAFETY_FIELDS = frozenset({"version", "active", "deleted"})
V2_UPDATE_FIELDS = V2_SAFETY_FIELDS | {"filters", "name", "key", "tags"}
V2_CREATE_FIELDS = V2_UPDATE_FIELDS - {"deleted"}
V2_APPROVAL_ACTIONS = ("feature_flag.enable", "feature_flag.disable", "feature_flag.update")
# Every family that can gate a flag write. The gate offers all of them and the product that
# owns the flag decides which one evaluates, so an experiment's flag is governed wherever it is
# edited rather than only through the experiment endpoints. See approvals' `ownership` module.
FLAG_WRITE_APPROVAL_ACTIONS = (
    *V2_APPROVAL_ACTIONS,
    "experiment.launch",
    "experiment.pause",
    "experiment.update",
)

_MISSING: Any = object()


def parse_created_by_ids(value: Any) -> list[int]:
    """Parse a `created_by_id` filter value into a list of user IDs.

    Accepts a single int/str, a comma-separated string, or a JSON-encoded list
    (as sent by the frontend creator multi-select). Keeps the original
    single-value query param working for existing API consumers.
    """
    if value is None:
        return []
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except (json.JSONDecodeError, ValueError, RecursionError):
                # Looks like a JSON list but doesn't parse — treat as no valid IDs
                # rather than comma-splitting, which would half-apply malformed input
                # (e.g. "[1,2" -> ["[1", "2"] -> silently filters by user 2).
                return []
        else:
            value = text.split(",")
    if not isinstance(value, list):
        value = [value]

    ids: list[int] = []
    for item in value:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return ids


# Fields that Rust's FeatureFlag struct expects for historical evaluation
RUST_FLAG_FIELDS = (
    "name",
    "active",
    "deleted",
    "version",
    "filters",
    "bucketing_identifier",
    "evaluation_runtime",
    "ensure_experience_continuity",
    "evaluation_tags",
)


def _is_enforce_feature_flag_write_scope_enabled(request, *, team_id: int | None) -> bool:
    # Rollout gate for the feature_flag:write enforcement below. Evaluated against the
    # organization that owns the *target* team, not the actor's current organization —
    # otherwise a multi-org user could dodge enforcement by switching their current org
    # to one where the rollout is off. Fails open (returns False) on missing context or
    # any error, so a flag-service outage degrades to warn-only rather than blocking
    # writes; the error is logged so a persistent failure is visible rather than silent.
    user = getattr(request, "user", None)
    if user is None or user.is_anonymous or team_id is None:
        return False
    try:
        organization_id = str(Team.objects.values_list("organization_id", flat=True).get(pk=team_id))
        return feature_enabled_or_false(
            ENFORCE_FEATURE_FLAG_WRITE_SCOPE_FLAG,
            user.distinct_id,
            groups={"organization": organization_id},
            group_properties={"organization": {"id": organization_id}},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("enforce_feature_flag_write_scope_eval_failed", exc_info=True)
        return False


def _scope_audit_identity(authenticator) -> tuple[list[str], str, str | None, str | None] | None:
    # (scopes, auth_kind, auth_id, auth_label) for a scoped token, or None for session and
    # other non-token auth. Scope extraction is single-sourced via get_authenticator_scopes
    # so the enforcement decision can't drift from APIScopePermission; the auth_kind/id/label
    # below are audit-log metadata only.
    scopes = get_authenticator_scopes(authenticator)
    if scopes is None:
        return None
    if isinstance(authenticator, PersonalAPIKeyAuthentication):
        key = authenticator.personal_api_key
        return scopes, "personal_api_key", key.id, key.label
    if isinstance(authenticator, OAuthAccessTokenAuthentication):
        raw_id = getattr(authenticator.access_token, "id", None)
        return scopes, "oauth_access_token", str(raw_id) if raw_id is not None else None, None
    if isinstance(authenticator, IDJagAccessTokenAuthentication):
        return scopes, "id_jag_access_token", None, None
    if isinstance(authenticator, WorkloadAccessTokenAuthentication):
        return scopes, "workload_access_token", authenticator.policy_id, None
    psak = authenticator.project_secret_api_key
    return scopes, "project_secret_api_key", str(getattr(psak, "id", "")) or None, None


def assert_feature_flag_write_scope(
    request,
    *,
    action: str,
    resource_scope: str,
    team_id: int | None = None,
    feature_flag_id: int | None = None,
) -> None:
    # Survey and Early Access Feature endpoints write FeatureFlag rows under their own
    # scope. Require feature_flag:write for those writes too: always audit-log when it's
    # missing, and raise once the rollout gate is enabled for the org.
    identity = _scope_audit_identity(getattr(request, "successful_authenticator", None))
    if identity is None:
        return  # session / cookie auth has no scopes; access control is handled elsewhere
    scopes, auth_kind, auth_id, auth_label = identity

    if "*" in scopes or "feature_flag:write" in scopes:
        return

    scope_audit_logger.warning(
        "feature_flag_write_via_other_scope",
        action=action,
        team_id=team_id,
        feature_flag_id=feature_flag_id,
        scopes=scopes,
        auth_kind=auth_kind,
        auth_id=auth_id,
        auth_label=auth_label,
        user_id=getattr(getattr(request, "user", None), "id", None),
    )

    if _is_enforce_feature_flag_write_scope_enabled(request, team_id=team_id):
        # Tailor the remediation to the token type — only personal API keys are edited on the
        # user-api-keys settings page; OAuth / ID-JAG / project-secret keys are managed elsewhere.
        if auth_kind == "personal_api_key":
            key_guidance = (
                f"Add `feature_flag:write` to your personal API key at "
                f"{settings.SITE_URL}/settings/user-api-keys (editing its scopes keeps the same key value), "
                f"or use a key with the `*` scope."
            )
        else:
            key_guidance = "Add `feature_flag:write` to the key you're using, or use a key with the `*` scope."
        raise exceptions.PermissionDenied(
            f"This action also modifies a feature flag, which requires the `feature_flag:write` scope "
            f"in addition to `{resource_scope}`. {key_guidance}"
        )


def _describe_behavioral_properties(behavioral_props: list[Property]) -> str | None:
    """Human-readable summary of which condition(s) on a cohort are behavioral, so a
    validation error can point at the specific thing to fix instead of a bare cohort name.
    Returns None if no properties parsed into a description (caller falls back to generic wording)."""
    seen: set[tuple[str, str]] = set()
    descriptions = []
    for prop in behavioral_props:
        marker = (prop.key, str(prop.value))
        if marker in seen:
            continue
        seen.add(marker)
        descriptions.append(f"'{prop.key}' ({prop.value})")

    if not descriptions:
        return None
    if len(descriptions) == 1:
        return descriptions[0]
    remaining = len(descriptions) - 1
    return f"{descriptions[0]} and {remaining} other{'s' if remaining != 1 else ''}"


def _validate_behavioral_cohort_for_feature_flag(
    cohort: Cohort, behavioral_props: list[Property], *, allow_realtime_backfilled: bool = False, request: Any = None
) -> None:
    """
    Raises a validation error unless the cohort is flag-compatible.

    When allow_realtime_backfilled is True, realtime cohorts that have been backfilled
    are permitted. Otherwise all behavioral cohorts are rejected. The error names the cohort
    only when the request's user can view it.
    """
    if allow_realtime_backfilled and cohort.is_flag_compatible:
        return
    viewable = bool(_viewable_cohort_ids([cohort], request))
    condition_description = _describe_behavioral_properties(behavioral_props) if viewable else None
    condition_clause = f" on {condition_description}" if condition_description else ""
    label = f"'{cohort.name}'" if viewable else f"with id {cohort.pk}"

    if allow_realtime_backfilled:
        if cohort.cohort_type != CohortType.REALTIME:
            raise serializers.ValidationError(
                detail=f"Cohort {label} has an event-based condition{condition_clause} and isn't a real-time cohort, so feature flags can't target it. Open the cohort's page to see why it isn't real-time.",
                code=BEHAVIOURAL_COHORT_FOUND_ERROR_CODE,
            )
        if not cohort.realtime_enabled:
            raise serializers.ValidationError(
                detail=f"Real-time is off for cohort {label}, so feature flags can't target it. Open the cohort's page to turn real-time on, or to see why it can't be turned on.",
                code=REALTIME_COHORT_NOT_READY_ERROR_CODE,
            )
        raise serializers.ValidationError(
            detail=f"Cohort {label} isn't ready for feature flags yet. Preparing a cohort usually takes under 30 minutes. Open the cohort to see whether PostHog is still preparing it, and try again once it shows as real-time.",
            code=REALTIME_COHORT_NOT_READY_ERROR_CODE,
        )

    raise serializers.ValidationError(
        detail=f"Cohort {label} has an event-based condition{condition_clause} and cannot be used in feature flags.",
        code=BEHAVIOURAL_COHORT_FOUND_ERROR_CODE,
    )


FEATURE_FLAG_CREATION_CONTEXT_CHOICES = (
    "feature_flags",
    "experiments",
    "surveys",
    "early_access_features",
    "web_experiments",
    "product_tours",
)

# A flag created to back one of these objects never passes through a form with a tag input, so the
# team's "require tags" setting would dead-end those flows rather than get anything tagged. The
# caller declares its own creation_context, so this exempts flows rather than enforcing anything on
# them - the setting is bookkeeping, not an access boundary.
TAG_REQUIREMENT_EXEMPT_CREATION_CONTEXTS = frozenset(FEATURE_FLAG_CREATION_CONTEXT_CHOICES) - {"feature_flags"}

REQUIRE_TAGS_ON_CREATE_ERROR = "Add at least one tag. This project requires new feature flags to be tagged."
REQUIRE_TAGS_ON_UPDATE_ERROR = "Keep at least one tag. This project requires feature flags to stay tagged."


def flag_version_conflict_message(sent_version: int, current_version: int) -> str:
    """Shared by the rollout actions and by the serializer's own precondition, so a caller that
    loses the race before the row lock and one that loses it after read the same sentence."""
    return (
        f"This feature flag has changed since version {sent_version}; it is now at version {current_version}. "
        "Nothing was written. Read the flag again and decide the change against its current definition."
    )


def flag_edit_conflict_message(last_modified_by: User | None, editor: Any) -> str:
    next_step = "Load the latest version and save again."
    if last_modified_by is None:
        return f"This feature flag changed since you started editing it. {next_step}"
    # One account also writes through other tabs, PostHog AI, the API, and linked experiments and
    # surveys, so its own email read back to it does not say where the newer change came from.
    if last_modified_by.pk == getattr(editor, "pk", None):
        return (
            "Your account changed this feature flag since you started editing it, from another tab, "
            f"PostHog AI, the API, or a linked experiment or survey. {next_step}"
        )
    return f"{last_modified_by.email} changed this feature flag since you started editing it. {next_step}"


# Legacy rows can hold a non-array `groups` or `properties`. jsonb_array_elements raises on those values.
_GROUP_PROPERTIES = jsonb_array_or_empty("grp->'properties'")

# A write locks its flags until no pass finds a new dependency or dependent. A pass can only find more after a
# concurrent write changed a locked row, so a few passes cover any realistic interleaving.
_MAX_LOCK_PASSES = 4


# The flags service reads a reference as an integer, so "007", "+7" and "7" name the same flag. Trimming the sign
# and the zeros once per reference lets one array comparison cover every flag id.
_FLAG_KEY_IS_ONE_OF = "regexp_replace(prop->>'key', '^[+]?0*', '') = ANY(%s)"


def find_dependent_flags(flag_to_check: FeatureFlag) -> list[FeatureFlag]:
    """Find all active flags that depend on the given flag via flag-type filter properties."""
    return list(
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (parameterized via params)
        FeatureFlag.objects.using(router.db_for_write(FeatureFlag))
        .filter(team__project_id=flag_to_check.team.project_id, active=True)
        .exclude(id=flag_to_check.id)
        .extra(
            where=[
                f"""
                    EXISTS (
                        SELECT 1 FROM jsonb_array_elements({jsonb_array_or_empty("filters->'groups'")}) AS grp
                        CROSS JOIN jsonb_array_elements({_GROUP_PROPERTIES}) AS prop
                        WHERE prop->>'type' = 'flag'
                        AND {_FLAG_KEY_IS_ONE_OF}
                    )
                    """
            ],
            params=[[str(flag_to_check.id)]],
        )
        .order_by("key")
    )


def _transitive_dependent_flags(flag: FeatureFlag) -> list[FeatureFlag]:
    """The active flags that depend on ``flag`` directly or through other active flags."""
    found: dict[int, FeatureFlag] = {}
    pending = [flag]
    while pending:
        for dependent in find_dependent_flags(pending.pop()):
            if dependent.id != flag.id and dependent.id not in found:
                found[dependent.id] = dependent
                pending.append(dependent)
    return list(found.values())


def raise_if_flag_has_dependents(
    flag: FeatureFlag,
    action: str = "disable",
    visible: Optional[Callable[[list[FeatureFlag]], list[FeatureFlag]]] = None,
) -> None:
    """Raise ValidationError if any active flags depend on *flag*.

    Centralises the format-and-raise logic so every caller (flag serializer,
    experiment service, bulk-delete) stays in sync automatically.
    `visible` narrows the flags the error names to the ones the caller can read.
    """
    dependent_flags = find_dependent_flags(flag)
    if not dependent_flags:
        return
    raise exceptions.ValidationError(
        f"Cannot {action} this feature flag because other flags depend on it: {_describe_flags(dependent_flags, visible)}. "
        "Please update or disable the dependent flags first."
    )


def _describe_flags(
    flags: list[FeatureFlag], visible: Optional[Callable[[list[FeatureFlag]], list[FeatureFlag]]] = None
) -> str:
    """Name the flags the caller can read, without naming or counting the ones they cannot."""
    readable = visible(flags) if visible else flags
    names = [f"{f.key} (ID: {f.id})" for f in readable[:5]]
    if len(readable) > 5:
        names.append(f"and {len(readable) - 5} more")
    if len(readable) < len(flags):
        names.append("other flags you don't have access to")
    return ", ".join(names)


DEPENDENCY_RUNTIME_MISMATCH = "dependency_runtime_mismatch"

_RUNTIME_DESCRIPTIONS = {
    "client": "client-side only",
    "server": "server-side only",
    "all": "on both client and server",
}


def _runtime(flag_runtime: str | None) -> str:
    # The flags service reads the stored runtime case-insensitively.
    return (flag_runtime or "all").lower()


def _describe_runtime(flag_runtime: str | None) -> str:
    runtime = _runtime(flag_runtime)
    return _RUNTIME_DESCRIPTIONS.get(runtime, runtime)


def _narrow_to_readable_flags(
    queryset: QuerySet[FeatureFlag], user: Any, access: Optional[ListAccessFilter]
) -> QuerySet[FeatureFlag]:
    """Apply a list-access decision to a flag queryset. A creator keeps access to their own flags."""
    if user is not None and user.is_anonymous:
        return queryset.none()
    if access is None:
        return queryset
    if access.only_allowed:
        return queryset.filter(Q(id__in=access.allowed_ids) | Q(created_by=user))
    if access.blocked_ids:
        return queryset.exclude(Q(id__in=access.blocked_ids) & ~Q(created_by=user))
    return queryset


def _runtime_supports_dependency(dependent_runtime: str | None, dependency_runtime: str | None) -> bool:
    # The flags service drops a flag outside the request's runtime and evaluates a dependency on it
    # as false. The dependency must therefore evaluate everywhere the dependent does.
    dependency = _runtime(dependency_runtime)
    return dependency == "all" or dependency == _runtime(dependent_runtime)


def _missing_dependency_error(flag_id: int) -> serializers.ValidationError:
    # A flag the caller cannot read raises this error too, so both cases must produce the same message.
    return serializers.ValidationError(f"Flag dependency references non-existent flag with ID {flag_id}")


def find_dependent_flags_batch(
    flags_to_check: list[FeatureFlag],
) -> dict[int, list[FeatureFlag]]:
    """Find all active flags that depend on any of the given flags via flag-type filter properties.

    Returns a dict mapping each flag ID to its list of dependent flags.
    This is more efficient than calling find_dependent_flags for each flag individually.
    """
    if not flags_to_check:
        return {}

    # All flags should be from the same team
    team = flags_to_check[0].team
    flag_ids = [f.id for f in flags_to_check]

    dependent_flags = list(
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (parameterized via params)
        FeatureFlag.objects.filter(team__project_id=team.project_id, active=True)
        .exclude(id__in=flag_ids)
        .extra(
            where=[
                f"""
                    EXISTS (
                        SELECT 1 FROM jsonb_array_elements({jsonb_array_or_empty("filters->'groups'")}) AS grp
                        CROSS JOIN jsonb_array_elements({_GROUP_PROPERTIES}) AS prop
                        WHERE prop->>'type' = 'flag'
                        AND {_FLAG_KEY_IS_ONE_OF}
                    )
                    """
            ],
            params=[[str(fid) for fid in flag_ids]],
        )
        .order_by("key")
    )

    # Build the result mapping by checking which flags each dependent flag depends on
    result: dict[int, list[FeatureFlag]] = {fid: [] for fid in flag_ids}

    for dep_flag in dependent_flags:
        try:
            conditions = dep_flag.conditions
        except ConfigFormatError:
            # The SQL candidate query matched this row on a flag reference, so keep it as a dependent of
            # every flag it names: deleting one of them would break a dependency we cannot read.
            for flag_id in set(flag_dependency_ids(dep_flag.filters or {})) & result.keys():
                result[flag_id].append(dep_flag)
            continue
        for located in _iter_flag_filter_properties(conditions):
            prop = located.prop
            if prop.get("type") == "flag" and parse_flag_reference(prop.get("key")) in result:
                dep_flag_id = parse_flag_reference(prop.get("key"))
                if dep_flag_id in result and dep_flag not in result[dep_flag_id]:
                    result[dep_flag_id].append(dep_flag)

    return result


def _get_flag_rollout_info(flag: FeatureFlag, checker: FeatureFlagStatusChecker) -> dict[str, Any]:
    """Compute rollout state for a flag to include in bulk delete response.

    Thin adapter over ``rollout_state_and_variant`` so the "fully rolled out"
    determination has a single source of truth. Maps the summary to the
    bulk-delete vocabulary:
      - rollout_state: "fully_rolled_out", "not_rolled_out", or "partial"
      - active_variant: variant key if a multivariate flag is fully rolled out to one variant
    """
    summary = checker.get_rollout_summary(flag)
    rollout_state, active_variant = checker.rollout_state_and_variant(flag, summary)
    return {"rollout_state": rollout_state, "active_variant": active_variant}


def calculate_filter_size_bytes(filters: dict | None) -> int:
    """Calculate the approximate byte size of a flag's filters JSON.

    Uses sorted keys and compact separators for consistent sizing regardless of
    dict ordering. The result differs slightly from PostgreSQL's JSONB text
    representation (which adds spaces after separators), but exact parity isn't
    needed -- these limits prevent abuse, not enforce precise measurements.
    """
    if not filters:
        return 0
    filter_json = json.dumps(filters, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return len(filter_json.encode("utf-8"))


V2_CONDITIONS_UNAVAILABLE_REASON = (
    "Per-rule analysis is not available for flags with config version 2. "
    "`condition_index` is the zero-based index of the deciding rule in `filters.rules`, or null when no rule decided."
)


def _filter_person_properties_for_flag(
    filters: dict[str, Any], person_properties: dict[str, Any], flag_key: str | None = None
) -> dict[str, Any]:
    """
    Filter person_properties to only include keys referenced by the given flag filters.

    For historical (timestamp-based) evaluations the caller must pass the
    *reconstructed* filters, not the live record's filters — otherwise the
    response can leak property values that weren't relevant at the requested
    point in time.

    Walks ``groups`` (regular release conditions),
    ``multivariate.override_property_values`` (per-variant property overrides),
    and the ``feature_enrollment`` flag (which implies ``$feature_enrollment/<key>``).
    Cohort-typed conditions reference person properties indirectly
    via the cohort definition; this helper does not resolve cohorts, so a flag
    whose only conditions are cohort lookups returns an empty person_properties
    block.
    """
    referenced_keys: set[str] = set()

    if filters.get("feature_enrollment") and flag_key:
        referenced_keys.add(f"$feature_enrollment/{flag_key}")

    for group in filters.get("groups", []) or []:
        for prop in group.get("properties", []) or []:
            if prop.get("type") == "person" and prop.get("key"):
                referenced_keys.add(prop["key"])

    for override in (filters.get("multivariate", {}) or {}).get("override_property_values", []) or []:
        if override.get("type") == "person" and override.get("key"):
            referenced_keys.add(override["key"])

    return {key: value for key, value in person_properties.items() if key in referenced_keys}


def _group_filter_type_index(
    prop: Mapping[str, Any], condition: Mapping[str, Any], flag_aggregation: int | None
) -> int | None:
    # Mirrors the flags service: a group filter's own group_type_index, else the condition's
    # aggregation, else the flag's.
    group_type_index = prop.get("group_type_index")
    if group_type_index is None:
        group_type_index = flag_filters.condition_aggregation(condition, flag_aggregation)
    # A malformed index reaches here before structural validation rejects it. None stands for any group type.
    return flag_edits.group_type_index(group_type_index)


def _group_type_indexes_for_condition_property(
    filters: dict[str, Any], condition_index: Any, key: str
) -> set[int | None]:
    # An index outside the conditions gives {None}, which stands for any group type.
    groups = filters.get("groups") or []
    if not isinstance(condition_index, int) or not 0 <= condition_index < len(groups):
        return {None}
    condition = groups[condition_index] or {}
    flag_aggregation = filters.get("aggregation_group_type_index")
    indexes: set[int | None] = {
        _group_filter_type_index(prop, condition, flag_aggregation)
        for prop in condition.get("properties") or []
        if isinstance(prop, dict) and prop.get("type") == "group" and prop.get("key") == key
    }
    return indexes if indexes else {None}


def _redact_restricted_actual_values(
    conditions: Any, filters: dict[str, Any], restricted: RestrictedPropertyNames
) -> Any:
    if (not restricted.person and not restricted.group) or not isinstance(conditions, list):
        return conditions

    def is_restricted(condition_index: Any, prop: dict[str, Any]) -> bool:
        key = _targeting_property_key(prop.get("key"))
        if key is None:
            return False
        if prop.get("type") != "group":
            return _TargetingPropertyFilter(key=key, is_group=False, group_type_index=None).is_restricted(restricted)
        return any(
            _TargetingPropertyFilter(key=key, is_group=True, group_type_index=index).is_restricted(restricted)
            for index in _group_type_indexes_for_condition_property(filters, condition_index, key)
        )

    redacted: list[Any] = []
    for condition in conditions:
        if not isinstance(condition, dict) or not isinstance(condition.get("properties"), list):
            redacted.append(condition)
            continue
        properties: list[Any] = []
        for prop in condition["properties"]:
            if isinstance(prop, dict) and is_restricted(condition.get("index"), prop):
                properties.append({**prop, "actual_value": None})
            else:
                properties.append(prop)
        redacted.append({**condition, "properties": properties})
    return redacted


# Serializer context key that marks an approved flag change request after its submission. Property access
# is checked when someone creates or edits a change, not when the system revalidates or applies it.
# Other callers set `approval_apply` only to keep the approval gate from firing. That key does not mean
# the property access checks already ran.
APPROVED_FLAG_CHANGE_REPLAY = "approved_flag_change_replay"

# Serializer context key that marks a write as a scheduled change that the dispatcher applies. The save checked
# its payload against the person who saved it. The change applies as saved even if that person's access has changed.
SCHEDULED_FLAG_CHANGE_APPLY = "scheduled_flag_change_apply"

_TARGETING_CONDITION_KEYS = ("groups", "super_groups", "holdout_groups")

# Each field the flags service reads when it buckets users, with how it reads the stored value.
_BUCKETING_FIELDS: dict[str, Callable[[Any], Any]] = {
    "key": lambda value: value,
    "bucketing_identifier": flag_edits.normalized_bucketing_identifier,
    "ensure_experience_continuity": flag_edits.normalized_experience_continuity,
}


def _restricted_flag_change_error(keys: set[str], what: str) -> serializers.ValidationError:
    return serializers.ValidationError(
        f"This flag's release conditions use properties you don't have access to ({', '.join(sorted(keys))}). "
        f"Ask someone with access to change {what}.",
        code="restricted_property",
    )


def _targeting_conditions(filters: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Each condition in ``filters`` that holds property filters, for v1 filters and v2 documents."""
    if detect_config_format(filters).kind == "v2":
        rules = filters.get("rules")
        candidates = (
            [rule.get("targeting") for rule in rules if isinstance(rule, Mapping)] if isinstance(rules, list) else []
        )
    else:
        candidates = [
            condition
            for key in _TARGETING_CONDITION_KEYS
            if isinstance(filters.get(key), list)
            for condition in filters[key]
        ]
    for condition in candidates:
        if isinstance(condition, Mapping) and isinstance(condition.get("properties"), list):
            yield condition


@frozen
class _TargetingPropertyFilter:
    key: str
    is_group: bool
    group_type_index: int | None

    def is_restricted(self, restricted: RestrictedPropertyNames) -> bool:
        names = restricted.group_property_names(self.group_type_index) if self.is_group else restricted.person
        return property_key_overlaps_restriction(self.key, names)


_PROPERTY_KEY_FIELD = PropertyKeyField()

# Matches PERSON_METADATA_KEY_PREFIX in rust/feature-flags/src/properties/property_matching.rs.
_PERSON_METADATA_KEY_PREFIX = "__posthog_person_metadata__"


def _targeting_property_key(value: Any) -> str | None:
    """The key as the key field stores it, or None when the field rejects it."""
    try:
        return _PROPERTY_KEY_FIELD.to_internal_value(value)
    except serializers.ValidationError:
        return None


def _targeting_property_filters(filters: Mapping[str, Any], flag_key: str | None) -> Iterator[_TargetingPropertyFilter]:
    """Each person or group property filter in the targeting of ``filters``.

    With ``flag_key``, a flag that gates on early access enrollment also yields the person
    property the flags service reads for it.
    """
    if flag_key is not None and filters.get("feature_enrollment") is True:
        yield _TargetingPropertyFilter(key=f"$feature_enrollment/{flag_key}", is_group=False, group_type_index=None)
    flag_aggregation = filters.get("aggregation_group_type_index")
    for condition in _targeting_conditions(filters):
        for prop in condition["properties"]:
            if not isinstance(prop, Mapping):
                continue
            key = _targeting_property_key(prop.get("key"))
            if key is None:
                continue
            prop_type = prop.get("type")
            if prop_type == "group":
                yield _TargetingPropertyFilter(
                    key=key,
                    is_group=True,
                    group_type_index=_group_filter_type_index(prop, condition, flag_aggregation),
                )
            elif prop_type in (None, "person"):
                yield _TargetingPropertyFilter(key=key, is_group=False, group_type_index=None)
            elif prop_type == "person_metadata":
                # The flags service looks this filter up in the person properties under the prefixed name.
                yield _TargetingPropertyFilter(
                    key=f"{_PERSON_METADATA_KEY_PREFIX}{key}", is_group=False, group_type_index=None
                )
            # Cohort, flag, event, and behavioral filters don't name a person or group property in `key`.


# The read path adds these keys to cohort conditions. Clients send them back. The flags service ignores them.
_COHORT_MARKER_KEYS = frozenset({"cohort_deleted", "cohort_missing"})

_NON_TARGETING_FILTER_KEYS = (
    frozenset({"payloads", "description", "metadata", "sort_key", "label", "name", "cohort_name", "group_key_names"})
    | _COHORT_MARKER_KEYS
)


# The flags service reads the JSON under these keys as text, so `2` and `2.0` differ.
_EXACT_TEXT_KEYS = frozenset({"key", "value", "default_value"})


def _targeting_part(value: Any) -> Any:
    """``value`` without the keys in ``_NON_TARGETING_FILTER_KEYS`` and without null values, at every depth.

    Every other key counts, so a field the flags service starts reading later counts as targeting too.
    """
    if isinstance(value, Mapping):
        return {
            key: json.dumps(item, sort_keys=True) if key in _EXACT_TEXT_KEYS else _targeting_part(item)
            for key, item in value.items()
            if key not in _NON_TARGETING_FILTER_KEYS and item is not None
        }
    if isinstance(value, list):
        return [_targeting_part(item) for item in value]
    return value


def _with_condition_aggregation(filters: Mapping[str, Any]) -> Mapping[str, Any]:
    """``filters`` with each condition's effective aggregation written out.

    An absent aggregation inherits the flag's group type and an explicit null means persons, so
    the two must not compare equal once ``_targeting_part`` drops nulls.
    """
    flag_aggregation = filters.get("aggregation_group_type_index")
    resolved = dict(filters)
    for key in _TARGETING_CONDITION_KEYS:
        conditions = filters.get(key)
        if isinstance(conditions, list):
            resolved[key] = [
                {
                    **condition,
                    "aggregation_group_type_index": flag_filters.condition_aggregation(condition, flag_aggregation),
                }
                if isinstance(condition, Mapping)
                else condition
                for condition in conditions
            ]
    return resolved


def _key_after_save(instance: FeatureFlag, sent_key: str | None, restoring: bool) -> str:
    # A restore puts the key back without its tombstone, so the enrollment property follows that key.
    return sent_key or (instance.key_without_tombstone() if restoring else instance.key)


def _filters_after_write(filters: Mapping[str, Any], stored: Mapping[str, Any]) -> Mapping[str, Any]:
    """The filters a write of ``filters`` leaves on a flag that stores ``stored``."""
    if detect_config_format(filters).kind == "v2" or detect_config_format(stored).kind == "v2":
        candidate = filters or stored
        try:
            return config_writes.resolve_identity(candidate, stored=stored)
        except ConfigValidationError:
            return candidate
    return {**stored, **filters}


def _same_targeting(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    # Python equality treats true as 1. canonical_value keeps them apart, as the flags service does.
    return canonical_value(_targeting_part(_with_condition_aggregation(left))) == canonical_value(
        _targeting_part(_with_condition_aggregation(right))
    )


def check_flag_limits_for_team(
    team_id: int,
    is_create: bool = True,
) -> None:
    """
    Check if creating a flag would exceed the team's flag count limit.

    Only enforced on create -- updates to existing flags don't change the count.
    """
    if not is_create:
        return

    count_limit = get_max_feature_flags_for_team(team_id)
    flag_count = FeatureFlag.objects.filter(team_id=team_id).count()

    if flag_count >= count_limit:
        raise serializers.ValidationError(
            f"Maximum of {count_limit:,} feature flags allowed per team. "
            f"Please delete unused flags or contact support to increase this limit."
        )


class _JSONNullResponse(Response):
    # DRF renders Response(None) as an empty body, and the SDKs' JSON parsers reject an empty body.
    # This response renders the JSON literal null. Its .data stays None, so the Rust shadow comparison,
    # which reads .data, still sees no payload.
    def __init__(self) -> None:
        super().__init__(None, headers={"Content-Type": "application/json"})

    # django-stubs types rendered_content as str, but DRF's Response returns bytes from it.
    @property
    def rendered_content(self) -> bytes:  # type: ignore[override]
        return b"null"


# Default per-key and per-team cap for remote_config. Both throttles below respect
# per-team overrides from REMOTE_CONFIG_RATE_LIMITS.
REMOTE_CONFIG_DEFAULT_RATE = "600/minute"


def _apply_remote_config_team_rate_override(throttle, view) -> None:
    # Raise or lower a specific team's remote_config cap via REMOTE_CONFIG_RATE_LIMITS. On any
    # lookup/parse failure, leave the default rate in place rather than failing the request.
    team_id = throttle.safely_get_team_id_from_view(view)
    if team_id:
        try:
            custom_rate = REMOTE_CONFIG_RATE_LIMITS.get(team_id)
            if custom_rate:
                num_requests, duration = throttle.parse_rate(custom_rate)
                throttle.rate = custom_rate
                throttle.num_requests = num_requests
                throttle.duration = duration
        except Exception:
            logger.exception("Error getting team-specific rate limit for team %s", team_id)


class RemoteConfigThrottle(PersonalOrProjectSecretApiKeyRateThrottle):
    # Per-key throttle; the PSAK-aware base also throttles PSAK requests, which the plain
    # PersonalApiKeyRateThrottle would let through.
    scope = "feature_flag_remote_config"
    rate = REMOTE_CONFIG_DEFAULT_RATE

    def allow_request(self, request, view):
        _apply_remote_config_team_rate_override(self, view)
        return super().allow_request(request, view)


class RemoteConfigProjectSecretApiKeyTeamThrottle(ProjectSecretApiKeyTeamRateThrottle):
    # Per-team aggregate cap stacked alongside the per-key RemoteConfigThrottle so a project can't
    # multiply its budget by minting many keys. Defense-in-depth for the new credential.
    scope = "feature_flag_remote_config_psak_team"
    rate = REMOTE_CONFIG_DEFAULT_RATE

    def allow_request(self, request, view):
        _apply_remote_config_team_rate_override(self, view)
        return super().allow_request(request, view)


class EvaluationTagsChecker:
    """Helper class to check if evaluation contexts feature is enabled.

    This avoids repeated feature flag checks during serialization by computing
    the result once per request.
    """

    @staticmethod
    def is_enabled(request) -> bool:
        """Check if evaluation contexts feature is enabled for the request user."""
        # request.user is None on facade system writes (ServiceRequest(None))
        if getattr(request, "user", None) is None or request.user.is_anonymous:
            return False

        # Check FLAG_EVALUATION_TAGS feature flag
        try:
            return feature_enabled_or_false(
                "flag-evaluation-tags",
                request.user.distinct_id,
                groups={"organization": str(request.user.organization.id)},
                group_properties={"organization": {"id": str(request.user.organization.id)}},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        except Exception:
            return False


class EvaluationContextSerializerMixin(serializers.Serializer):
    """
    Serializer mixin that handles evaluation contexts for feature flags.

    Evaluation contexts are independent from organizational tags — they control
    where flags evaluate at runtime (e.g. "production", "staging"). Backed by
    the EvaluationContext model, not the Tag model.
    """

    evaluation_contexts = serializers.ListField(required=False, write_only=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)

        if hasattr(self, "initial_data") and "evaluation_contexts" in self.initial_data:
            raw = self.initial_data["evaluation_contexts"]
            if raw is not None:
                if not isinstance(raw, list) or len(raw) > 50:
                    raise serializers.ValidationError("evaluation_contexts must be a list of at most 50 items.")
                for item in raw:
                    if not isinstance(item, str) or len(item) > 255:
                        raise serializers.ValidationError("Invalid evaluation context name.")
                # The requirement check and the write must see the same names. A list of blank names must
                # count as empty.
                attrs["evaluation_contexts"] = sorted(normalize_context_names(raw))

        return attrs

    def _is_evaluation_contexts_feature_enabled(self):
        """Check if FLAG_EVALUATION_TAGS feature flag is enabled."""
        if "request" not in self.context:
            return False

        return EvaluationTagsChecker.is_enabled(self.context["request"])

    def _attempt_set_evaluation_contexts(self, evaluation_contexts: list[str] | None, obj: FeatureFlag | None) -> None:
        """Update evaluation contexts for a feature flag using efficient diff logic."""
        if not obj:
            return

        if not self._is_evaluation_contexts_feature_enabled():
            return

        self._write_evaluation_contexts(evaluation_contexts, obj)

    def _write_evaluation_contexts(self, evaluation_contexts: list[str] | None, obj: FeatureFlag) -> None:
        from products.feature_flags.backend.models.evaluation_context import (
            EvaluationContext,
            FeatureFlagEvaluationContext,
        )

        deduped_set = normalize_context_names(evaluation_contexts or [])

        current_context_names = set(
            FeatureFlagEvaluationContext.objects.filter(feature_flag=obj)
            .select_related("evaluation_context")
            .values_list("evaluation_context__name", flat=True)
        )

        to_add = deduped_set - current_context_names
        to_remove = current_context_names - deduped_set

        if to_remove:
            FeatureFlagEvaluationContext.objects.filter(
                feature_flag=obj, evaluation_context__name__in=to_remove
            ).delete()

        if to_add:
            # Updates insert inside the flag's transaction. One insert order keeps saves of different flags that add
            # the same names from deadlocking on the unique name index.
            for name in sorted(to_add):
                ctx, _ = EvaluationContext.objects.get_or_create(name=name, team_id=obj.team_id)
                FeatureFlagEvaluationContext.objects.create(feature_flag=obj, evaluation_context=ctx)

        if to_add or to_remove:
            self._log_evaluation_context_change(
                obj,
                before=sorted(current_context_names),
                after=sorted(deduped_set),
            )

    def _log_evaluation_context_change(self, obj: FeatureFlag, before: list[str], after: list[str]) -> None:
        request = self.context.get("request")
        was_impersonated = is_impersonated(request)

        log_activity(
            organization_id=obj.team.organization_id,
            team_id=obj.team_id,
            user=request.user if request else obj.last_modified_by,
            was_impersonated=was_impersonated,
            item_id=obj.id,
            scope="FeatureFlag",
            activity="updated",
            detail=Detail(
                name=obj.key,
                changes=[
                    Change(
                        type="FeatureFlag",
                        field="evaluation_contexts",
                        action="changed",
                        before=before,
                        after=after,
                    )
                ],
            ),
        )

    def to_representation(self, obj):
        ret = super().to_representation(obj)

        context_names: list[str] = []

        if hasattr(obj, "_prefetched_objects_cache") and "flag_evaluation_contexts" in obj._prefetched_objects_cache:
            context_names = [ec.evaluation_context.name for ec in obj.flag_evaluation_contexts.all()]
        elif hasattr(obj, "flag_evaluation_contexts"):
            context_names = [
                ec.evaluation_context.name
                for ec in obj.flag_evaluation_contexts.select_related("evaluation_context").all()
            ]

        ret["evaluation_contexts"] = context_names

        return ret


# Master constructed Property(**prop) on every write, so it accepted any type the Property
# model knows; the narrower flags-only set belongs to the switch-gated structural tier.
# Exactly the variants Rust's flag-side PropertyType deserializes. Not the generic PostHog
# PropertyType union, which includes types like "event" that the flag service has no variant
# for: the hypercache payload is deserialized whole, so one such property fails the team's
# entire cached flag set. person_metadata is here because Rust accepts it — the narrower
# four-type set the structural tier enforces is a policy choice, not a serde limit.
_RUST_PROPERTY_TYPES: frozenset[str] = frozenset({*FEATURE_FLAG_PROPERTY_TYPES, "person_metadata"})


def _validate_blast_radius_property_types(condition: object) -> None:
    # Sizing runs the caller's condition as a query, so it accepts only the property types a saved flag accepts.
    # The check sits here and not in user_blast_radius.py, because workflows size event and hogql filters
    # through those helpers.
    if not isinstance(condition, dict):
        raise exceptions.ValidationError({"condition": "The condition must be an object."})
    supported = ", ".join(sorted(_RUST_PROPERTY_TYPES))
    for prop in iter_raw_condition_properties(condition.get("properties")):
        prop_type = prop.get("type") if isinstance(prop, dict) else None
        if not isinstance(prop_type, str):
            raise exceptions.ValidationError(
                {"filters": f"Each release condition property needs a type. Use one of: {supported}."}
            )
        if prop_type not in _RUST_PROPERTY_TYPES:
            raise exceptions.ValidationError(
                {
                    "filters": f"Property type '{prop_type}' isn't supported in release conditions. "
                    f"Use one of: {supported}."
                }
            )


def _filters_rule_is_enforced(rule_id: str | None) -> bool:
    """Whether a violation of `rule_id` rejects the write, per the #50084 staged rollout.

    DRF types an error's code as optional, so a violation can arrive without one. It matches
    no rule id, which leaves it rejecting only once every rule is enforced.
    """
    enforced = settings.FEATURE_FLAG_FILTERS_ENFORCED_RULES
    return "*" in enforced or rule_id in enforced


def _all_filters_rules_are_enforced() -> bool:
    """Whether the rollout has reached every rule.

    Two behaviors stay all-or-nothing because they are not attached to any single rule:
    the serde-fidelity guard below, and preserving unknown keys through normalization.
    Both hold their pre-rollout behavior until the last rule goes in.
    """
    return "*" in settings.FEATURE_FLAG_FILTERS_ENFORCED_RULES


def _reject_serde_unsafe_filters(filters: Any) -> None:
    """Serde-fidelity guard on incoming filters, independent of which rules are enforced.

    These are the pre-#50084 procedural type/bounds checks: values that fail serde in the
    Rust flag service and poison the team's flag cache. A rule that is not yet enforced only
    logs, so this keeps the poisoning class rejected exactly as it was before the rollout
    started. Only called until every rule is enforced: after that the structural tier covers
    all of this with better per-rule error codes. DELETE together with the rollout setting
    once every rule is in.
    """
    if not isinstance(filters, dict):
        raise serializers.ValidationError(f"Filters must be a dictionary, got {type(filters).__name__}")

    def _validate_rollout_percentage(value: Any, path: str, *, allow_null: bool = True) -> None:
        if value is None:
            if not allow_null:
                raise serializers.ValidationError(f"{path} must be a number, got null")
            return
        # Check bool before int/float because bool is a subclass of int
        if isinstance(value, bool) or not isinstance(value, int | float):
            expected = "a number or null" if allow_null else "a number"
            raise serializers.ValidationError(f"{path} must be {expected}, got {type(value).__name__}")
        if not math.isfinite(value):
            raise serializers.ValidationError(f"{path} must be finite, got {value}")
        if value < 0 or value > 100:
            raise serializers.ValidationError(f"{path} must be between 0 and 100, got {value}")

    def _validate_integer(value: Any, path: str, *, min_value: int, max_value: int) -> None:
        # Check bool before int because bool is a subclass of int
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise serializers.ValidationError(f"{path} must be an integer or null, got {type(value).__name__}")
        if value is not None and (value < min_value or value > max_value):
            raise serializers.ValidationError(f"{path} must be between {min_value} and {max_value}, got {value}")

    _validate_integer(
        filters.get("aggregation_group_type_index"),
        "aggregation_group_type_index",
        min_value=I32_MIN,
        max_value=I32_MAX,
    )

    early_exit = filters.get("early_exit")
    if early_exit is not None and not isinstance(early_exit, bool):
        raise serializers.ValidationError(f"early_exit must be a boolean or null, got {type(early_exit).__name__}")
    feature_enrollment = filters.get("feature_enrollment")
    if feature_enrollment is not None and not isinstance(feature_enrollment, bool):
        raise serializers.ValidationError(
            f"feature_enrollment must be a boolean or null, got {type(feature_enrollment).__name__}"
        )

    holdout = filters.get("holdout")
    if holdout is not None:
        if not isinstance(holdout, dict):
            raise serializers.ValidationError(f"holdout must be a dictionary or null, got {type(holdout).__name__}")
        _validate_integer(holdout.get("id"), "holdout.id", min_value=I64_MIN, max_value=I64_MAX)
        if "id" not in holdout or holdout.get("id") is None:
            raise serializers.ValidationError("holdout.id must be an integer")
        exclusion_percentage = holdout.get("exclusion_percentage")
        if isinstance(exclusion_percentage, bool) or not isinstance(exclusion_percentage, int | float):
            raise serializers.ValidationError("holdout.exclusion_percentage must be a number")
        if not math.isfinite(exclusion_percentage):
            raise serializers.ValidationError("holdout.exclusion_percentage must be finite")

    groups = filters.get("groups", [])
    if not isinstance(groups, list):
        raise serializers.ValidationError(f"groups must be a list, got {type(groups).__name__}")
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict):
            raise serializers.ValidationError(f"groups[{group_index}] must be a dictionary, got {type(group).__name__}")
        variant = group.get("variant")
        if variant is not None and not isinstance(variant, str):
            raise serializers.ValidationError(
                f"groups[{group_index}].variant must be a string or null, got {type(variant).__name__}"
            )
        _validate_rollout_percentage(group.get("rollout_percentage"), f"groups[{group_index}].rollout_percentage")
        _validate_integer(
            group.get("aggregation_group_type_index"),
            f"groups[{group_index}].aggregation_group_type_index",
            min_value=I32_MIN,
            max_value=I32_MAX,
        )

        # `or []` would let a falsy non-list (an empty dict) skip the type check below, and
        # Rust can't deserialize an object into Vec<PropertyFilter>. Null stays allowed:
        # properties is Option<Vec<..>> there.
        properties = group.get("properties")
        properties = [] if properties is None else properties
        if not isinstance(properties, list):
            raise serializers.ValidationError(
                f"groups[{group_index}].properties must be a list, got {type(properties).__name__}"
            )
        for prop_index, prop in enumerate(properties):
            if not isinstance(prop, dict):
                raise serializers.ValidationError(
                    f"groups[{group_index}].properties[{prop_index}] must be a dictionary, got {type(prop).__name__}"
                )
            _validate_integer(
                prop.get("group_type_index"),
                f"groups[{group_index}].properties[{prop_index}].group_type_index",
                min_value=I32_MIN,
                max_value=I32_MAX,
            )
            negation = prop.get("negation")
            if negation is not None and not isinstance(negation, bool):
                raise serializers.ValidationError(
                    f"groups[{group_index}].properties[{prop_index}].negation must be a boolean or null"
                )

    multivariate = filters.get("multivariate")
    if multivariate is not None and not isinstance(multivariate, dict):
        raise serializers.ValidationError(
            f"multivariate must be a dictionary or null, got {type(multivariate).__name__}"
        )
    if isinstance(multivariate, dict) and multivariate.get("variants") is None:
        raise serializers.ValidationError("multivariate.variants must be a list")
    variants = (multivariate or {}).get("variants")
    variants = [] if variants is None else variants
    if not isinstance(variants, list):
        raise serializers.ValidationError(f"multivariate.variants must be a list, got {type(variants).__name__}")
    for var_index, variant_item in enumerate(variants):
        if not isinstance(variant_item, dict):
            raise serializers.ValidationError(
                f"multivariate.variants[{var_index}] must be a dictionary, got {type(variant_item).__name__}"
            )
        # Rust declares MultivariateFlagVariant.key as a required String, so a variant without
        # one fails the team's whole hypercache payload rather than just its own flag.
        if not isinstance(variant_item.get("key"), str):
            raise serializers.ValidationError(f"multivariate.variants[{var_index}].key must be a string")
        name = variant_item.get("name")
        if name is not None and not isinstance(name, str):
            raise serializers.ValidationError(f"multivariate.variants[{var_index}].name must be a string or null")
        _validate_rollout_percentage(
            variant_item.get("rollout_percentage"),
            f"multivariate.variants[{var_index}].rollout_percentage",
            allow_null=False,
        )

    # An operator or type string Rust doesn't know fails serde on the hypercache blob, which
    # Django serializes whole — the per-flag skip in the Rust Postgres path never sees it, so
    # one bad property takes out the team's cached flag set. Aliases count as known: master
    # canonicalized them before checking.
    for located in _iter_flag_filter_properties(filters.get("groups")):
        operator = located.prop.get("operator")
        if operator is not None and (
            not isinstance(operator, str)
            or (operator not in FEATURE_FLAG_SUPPORTED_OPERATORS and operator not in FEATURE_FLAG_OPERATOR_ALIASES)
        ):
            raise serializers.ValidationError(f"{located.path}.operator: unsupported operator for feature flags")
        # Rust's PropertyFilter declares key and type as required (Option-typed fields are the
        # optional ones), so a property missing either fails the whole payload, not just itself.
        prop_key = located.prop.get("key")
        if prop_key is None or isinstance(prop_key, bool) or not isinstance(prop_key, str | int | float):
            raise serializers.ValidationError(f"{located.path}.key: a property key is required")
        prop_type = located.prop.get("type")
        if not isinstance(prop_type, str) or prop_type not in _RUST_PROPERTY_TYPES:
            raise serializers.ValidationError(f"{located.path}.type: invalid property type")

    # Explicit null is allowed (Rust reads payloads as an Option) even though the old check
    # rejected it — the structural tier owns that looser, serde-faithful contract.
    payloads = filters.get("payloads")
    if payloads is not None and not isinstance(payloads, dict):
        raise serializers.ValidationError("Payloads must be passed as a dictionary")
    # A payload string that doesn't parse is one an SDK can't JSON.parse at evaluation time,
    # and master rejected it. Plain json.loads on purpose: NaN tolerance matches master, while
    # the stricter allow_nan=False contract belongs to the switch-gated structural tier.
    for payload_key, payload_value in (payloads or {}).items():
        if isinstance(payload_value, str):
            try:
                json.loads(payload_value)
            except json.JSONDecodeError:
                raise serializers.ValidationError(f"Payload for key '{payload_key}' is not valid JSON.")


@frozen
class _FlagFilterProperty:
    group_index: int
    property_index: int
    prop: dict[str, Any]

    @property
    def path(self) -> str:
        """Error-message prefix pointing at this property inside `filters`."""
        return f"groups[{self.group_index}].properties[{self.property_index}]"


def _iter_flag_filter_properties(groups: Any) -> Iterator[_FlagFilterProperty]:
    """Yield each well-formed property filter found under `groups`.

    Malformed entries are skipped instead of crashing: they can only occur while the rule
    that would reject them is still rolling out (#50084), and logging must never 500.
    """
    if not isinstance(groups, list):
        return
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        properties = group.get("properties")
        if not isinstance(properties, list):
            continue
        for prop_index, prop in enumerate(properties):
            if isinstance(prop, dict):
                yield _FlagFilterProperty(
                    group_index=group_index,
                    property_index=prop_index,
                    prop=cast(dict[str, Any], prop),
                )


def _condition_cohort_id(value: Any) -> int | None:
    """Return the cohort id a condition's value names, or None when the value is not an id."""
    # The Rust flag evaluator (PropertyFilter::get_cohort_id) accepts only a JSON integer or a string that
    # parse::<i32>() accepts (ASCII digits with an optional sign), and only when the id fits in 32 bits.
    # It rejects a float such as 42.5, which int() would truncate to a live cohort's id.
    # A JSON true is the Python integer 1, so the bool check must come before the int check.
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not re.fullmatch(r"[+-]?[0-9]+", value):
            return None
        try:
            value = int(value)
        except ValueError:
            # Python refuses to convert a string with more digits than sys.get_int_max_str_digits().
            return None
    if isinstance(value, int) and -(2**31) <= value < 2**31:
        return value
    return None


# The evaluator parses these fields and keeps every other key, display keys included, without checking it.
_EVALUATED_PROPERTY_FIELDS = ("key", "value", "type", "operator", "negation", "group_type_index")


def _cohort_condition_effect(prop: Mapping[str, Any]) -> tuple[str, bool]:
    """Return how the evaluator applies a cohort condition: its operator effect and its negation.

    The evaluator rejects a property that FlagPropertySerializer rejects, and an ORM write can store one.
    It reads an absent operator as `in`, and any operator except `in` or `not_in` matches nobody.
    """
    operator = prop.get("operator")
    if operator not in (None, "in", "not_in"):
        return "matches_nobody", False
    evaluated = {field: prop[field] for field in _EVALUATED_PROPERTY_FIELDS if field in prop}
    if not FlagPropertySerializer(data=evaluated).is_valid():
        return "matches_nobody", False
    return operator or "in", bool(prop.get("negation"))


def _aggregation_key(aggregation: Any) -> Any:
    # Python hashes False like 0 and can't hash a list, but the evaluator accepts only an int or null.
    if aggregation is None or (isinstance(aggregation, int) and not isinstance(aggregation, bool)):
        return aggregation
    return f"invalid:{json.dumps(aggregation, sort_keys=True, default=str)}"


def _cohort_references(filters: Mapping[str, Any]) -> collections.Counter:
    """Count the cohort conditions in `filters`.

    Two conditions count as one reference when the evaluator applies them to the same cohort the same way.
    """
    groups = filters.get("groups") or []
    flag_aggregation = filters.get("aggregation_group_type_index")
    references: collections.Counter = collections.Counter()
    for located in _iter_flag_filter_properties(groups):
        prop = located.prop
        cohort_id = _condition_cohort_id(prop.get("value"))
        if prop.get("type") != "cohort" or cohort_id is None:
            continue
        aggregation = flag_filters.condition_aggregation(groups[located.group_index], flag_aggregation)
        references[(cohort_id, *_cohort_condition_effect(prop), _aggregation_key(aggregation))] += 1
    return references


def _cohort_access_denied(cohort_id: int) -> serializers.ValidationError:
    return serializers.ValidationError(
        detail=f"You don't have access to cohort with id {cohort_id}. Choose another cohort or remove this condition.",
        code="cohort_access_denied",
    )


def _load_condition_cohort_objects(values: Iterable[Any], project_id: int) -> dict[int, Cohort]:
    """Return the project's cohorts that the condition values name, deleted cohorts included."""
    ids = {cohort_id for cohort_id in map(_condition_cohort_id, values) if cohort_id is not None}
    # A batched lookup would be a new query shape into the cohorts product, which the boundary check refuses.
    cohorts = (Cohort.objects.filter(pk=cohort_id, team__project_id=project_id).first() for cohort_id in ids)
    return {cohort.pk: cohort for cohort in cohorts if cohort is not None}


def _viewable_cohort_ids(cohorts: Iterable[Cohort], request: Any) -> set[int]:
    """Return the ids of the cohorts that the request's user can view.

    A request without a user, such as a facade system write or a restore check that names no user,
    can view every cohort.
    """
    cohorts = list(cohorts)
    if not cohorts or getattr(request, "user", None) is None:
        return {cohort.pk for cohort in cohorts}
    subject = request_subject(request)
    viewable = authorization.check(
        [CheckRequest(resource=resource_for_object(cohort), action=Action.VIEW, subject=subject) for cohort in cohorts]
    )
    return {cohort.pk for cohort, ok in zip(cohorts, viewable, strict=True) if ok}


def _validate_cohort_reference(cohort_id: Any, cohorts_by_id: Mapping[int, Cohort], viewable_ids: set[int]) -> Cohort:
    """Return the cohort a release condition targets, or raise if the flag cannot evaluate it.

    The flag evaluator loads only non-deleted cohorts. A request that reaches a condition on a
    deleted cohort therefore fails the whole flag. The lookup includes deleted cohorts so that the
    error can name the cohort. The error names a cohort only when the user can view it.
    """
    parsed_id = _condition_cohort_id(cohort_id)
    cohort = cohorts_by_id.get(parsed_id) if parsed_id is not None else None
    if cohort is None:
        raise serializers.ValidationError(
            detail=f"Cohort with id {cohort_id} does not exist",
            code="cohort_does_not_exist",
        )
    if cohort.deleted:
        raise serializers.ValidationError(
            detail=f"Cohort {cohort_label(cohort, cohort.pk in viewable_ids)} has been deleted. Restore the cohort, choose another cohort, or remove this condition.",
            code="cohort_does_not_exist",
        )
    return cohort


def _cohort_properties(groups: Any) -> Iterator[dict[str, Any]]:
    """Yield the cohort properties in a v1 document's release condition groups."""
    for located in _iter_flag_filter_properties(groups):
        if located.prop.get("type") == PropertyFilterType.COHORT:
            yield located.prop


def validate_stored_cohort_references(flag: FeatureFlag, request: Any = None) -> None:
    """Raise if a stored release condition targets a cohort the flag cannot evaluate.

    The error names a cohort only when the request's user can view it.
    """
    # Only config version 1 can reference a cohort.
    if detect_config_format(flag.filters).kind != "v1":
        return
    values = [prop.get("value") for prop in _cohort_properties(flag.conditions)]
    if not values:
        return
    cohorts_by_id = _load_condition_cohort_objects(values, flag.team.project_id)
    # View access only decides whether a deleted cohort's error names it.
    viewable_ids = _viewable_cohort_ids([cohort for cohort in cohorts_by_id.values() if cohort.deleted], request)
    for value in values:
        _validate_cohort_reference(value, cohorts_by_id, viewable_ids)


# The same bound as the projects of a flag copy.
MAX_REPLICATION_TARGETS = 50
REPLICATE_TO_HELP = (
    f"IDs of the projects this flag replicates to, at most {MAX_REPLICATION_TARGETS}. Each one must receive flags "
    "from this project. "
    "The name, the key, the variants and the parts in replicated_parts replicate. On/off and rollout percentages "
    "stay per project, a new replica starts off, and a new condition arrives in a replica at 0%. "
    "Send the full list: a project left out stops receiving changes, and its replica becomes a normal flag."
)
REPLICATED_PARTS_HELP = (
    "The parts of this flag that its replicas keep in sync: conditions (the release conditions) and payloads. "
    "A part left out arrives only when the sync creates a replica, and after that each project keeps its own. "
    "A variant that is new to a replica still brings its payload. Defaults to every part when the flag starts "
    "replicating, and to the parts it keeps in sync after that."
)
TAKE_OVER_EXISTING_FLAGS_HELP = (
    "Confirm that a flag with the same key in a project in replicate_to becomes a replica. It keeps its "
    "on/off state, and only its conditions identical to this flag's keep their rollout."
)
CONDITION_IDS_HELP = (
    "Only for a flag that replicates: one ID per release condition, in the order of filters.groups, so each "
    "project keeps its rollout of a condition after an edit. Send the IDs you read, and null for a new "
    "condition. Without them, a save may change only one condition at a time."
)
# When a save replicates, validate() keeps these in validated_data so that a change request stores them, and its
# replay checks and applies them again. create() and update() remove them because they aren't flag fields.
REPLICATION_REQUEST_FIELDS = ("replicate_to", "replicated_parts", "take_over_existing_flags")


class FeatureFlagReplicationRequestSchemaSerializer(serializers.Serializer):
    replicate_to = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        max_length=MAX_REPLICATION_TARGETS,
        help_text=REPLICATE_TO_HELP,
    )
    replicated_parts = serializers.ListField(
        child=serializers.ChoiceField(choices=FeatureFlagReplicatedPart.choices),
        required=False,
        help_text=REPLICATED_PARTS_HELP,
    )
    take_over_existing_flags = serializers.BooleanField(required=False, help_text=TAKE_OVER_EXISTING_FLAGS_HELP)
    condition_ids = serializers.ListField(
        child=serializers.CharField(allow_null=True), required=False, allow_null=True, help_text=CONDITION_IDS_HELP
    )


class FeatureFlagCreateRequestSchemaSerializer(FeatureFlagReplicationRequestSchemaSerializer):
    key = serializers.CharField(required=False, help_text="Feature flag key.")
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Feature flag description (stored in the `name` field for backwards compatibility).",
    )
    filters = FeatureFlagFiltersSchemaSerializer(required=False, help_text="Feature flag targeting configuration.")
    active = serializers.BooleanField(required=False, help_text="Whether the feature flag is active.")
    archived = serializers.BooleanField(
        required=False,
        help_text="Whether the flag is archived. Archived flags are hidden from the flag list by default and must be disabled (`active: false`).",
    )
    tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Organizational tags for this feature flag.",
    )
    evaluation_contexts = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Evaluation contexts that control where this flag evaluates at runtime.",
    )
    is_remote_configuration = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether this flag is a remote configuration flag that delivers a payload rather than gating a feature.",
    )
    ensure_experience_continuity = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether to persist a user's flag value across the anonymous-to-identified transition "
        "(the 'persist across authentication steps' option). Incompatible with device_id bucketing.",
    )
    evaluation_runtime = serializers.ChoiceField(
        choices=FeatureFlag.EVALUATION_RUNTIME_CHOICES,
        required=False,
        allow_null=True,
        help_text="Where this flag is allowed to evaluate: 'server' (server-side SDKs only), "
        "'client' (client-side SDKs only), or 'all' (both). Defaults to 'all'.",
    )
    bucketing_identifier = serializers.ChoiceField(
        choices=FeatureFlag.BUCKETING_IDENTIFIER_CHOICES,
        required=False,
        allow_null=True,
        help_text="Identifier used to bucket users into rollout percentages and variants: 'distinct_id' "
        "(user ID, the default) or 'device_id'. Using 'device_id' is incompatible with ensure_experience_continuity=True.",
    )


ROLLBACK_REASON_FIELDS = frozenset({"ask_rollback_reason", "rollback_reason", "rollback_reason_note"})


class FeatureFlagRollbackReasonSerializer(serializers.Serializer):
    ask_rollback_reason = serializers.BooleanField(
        required=False,
        default=False,
        help_text="When true, the edit lowers the flag's exposure, and the request sends no `rollback_reason`, the "
        "flag is not saved and the response is a 409 with the code `rollback_reason_required`. Send the edit again "
        "without this field to save it, with or without a `rollback_reason`. Ignored for an edit that needs approval "
        "and for a config version 2 flag.",
    )
    rollback_reason = serializers.ChoiceField(
        choices=RollbackReason.choices,
        required=False,
        allow_null=True,
        help_text="Why this edit lowers the flag's exposure, for example a rollback after errors. Stored on the "
        "activity log entry of the edit. Not stored for an edit that needs approval or for a config version 2 flag.",
    )
    rollback_reason_note = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=1000,
        help_text="A free-text note for `rollback_reason`. Requires `rollback_reason`.",
    )

    def validate(self, attrs: dict) -> dict:
        if attrs.get("rollback_reason_note") and not attrs.get("rollback_reason"):
            raise serializers.ValidationError({"rollback_reason_note": "Send a rollback_reason with the note."})
        return attrs


class FeatureFlagPartialUpdateRequestSchemaSerializer(
    FeatureFlagRollbackReasonSerializer, FeatureFlagReplicationRequestSchemaSerializer
):
    key = serializers.CharField(required=False, help_text="Feature flag key.")
    name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Feature flag description (stored in the `name` field for backwards compatibility).",
    )
    filters = FeatureFlagFiltersSchemaSerializer(required=False, help_text="Feature flag targeting configuration.")
    active = serializers.BooleanField(required=False, help_text="Whether the feature flag is active.")
    archived = serializers.BooleanField(
        required=False,
        help_text="Whether the flag is archived. Archived flags are hidden from the flag list by default and must be disabled (`active: false`).",
    )
    tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Organizational tags for this feature flag.",
    )
    evaluation_contexts = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Evaluation contexts that control where this flag evaluates at runtime.",
    )
    is_remote_configuration = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether this flag is a remote configuration flag that delivers a payload rather than gating a feature.",
    )
    ensure_experience_continuity = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether to persist a user's flag value across the anonymous-to-identified transition "
        "(the 'persist across authentication steps' option). Incompatible with device_id bucketing.",
    )
    evaluation_runtime = serializers.ChoiceField(
        choices=FeatureFlag.EVALUATION_RUNTIME_CHOICES,
        required=False,
        allow_null=True,
        help_text="Where this flag is allowed to evaluate: 'server' (server-side SDKs only), "
        "'client' (client-side SDKs only), or 'all' (both). Defaults to 'all'.",
    )
    bucketing_identifier = serializers.ChoiceField(
        choices=FeatureFlag.BUCKETING_IDENTIFIER_CHOICES,
        required=False,
        allow_null=True,
        help_text="Identifier used to bucket users into rollout percentages and variants: 'distinct_id' "
        "(user ID, the default) or 'device_id'. Using 'device_id' is incompatible with ensure_experience_continuity=True.",
    )
    version = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text=(
            "The `version` from your most recent read of this flag. Required when the flag's `filters.version` is "
            "2: the update is then refused with 409 if anyone else changed the flag after that version. Other flags "
            "do not check it."
        ),
    )


class FeatureFlagExperimentSetMetadataSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID of the experiment linked to this flag.")
    name = serializers.CharField(help_text="Name of the experiment linked to this flag.")
    is_running = serializers.BooleanField(
        help_text="Whether the experiment is currently running (started and not yet stopped). "
        "A running experiment blocks deletion of the linked flag."
    )
    feature_flag_rule_id = serializers.UUIDField(
        allow_null=True,
        help_text="The experiment rule of the flag that this experiment runs on, for a flag with rules. "
        "A rule runs one experiment.",
    )


CONDITION_COHORTS_CONTEXT_KEY = "feature_flag_condition_cohorts"
# Serializer context that caches, per project, whether the reader may see a project a flag replicates to or from.
REPLICATION_VISIBLE_PROJECTS_CONTEXT_KEY = "replication_visible_projects"
# Serializer context for a write that the replication sync makes. It sets the replica's condition IDs itself.
REPLICATION_SYNC_CONTEXT_KEY = "replication_sync"


@frozen
class _ConditionCohort:
    name: str | None
    deleted: bool


def _load_condition_cohorts(flags: Iterable[FeatureFlag], project_id: int) -> dict[int, _ConditionCohort]:
    """Load the cohorts that the flags' release conditions target, keyed by id.

    Deleted cohorts are included so that a condition on one can show its name. An id with no
    cohort in the project has no entry.
    """
    cohort_ids: set[int] = set()
    for flag in flags:
        if detect_config_format(flag.filters).kind != "v1":
            continue
        for cohort_prop in _cohort_properties(flag.conditions):
            cohort_id = _condition_cohort_id(cohort_prop.get("value"))
            if cohort_id is not None:
                cohort_ids.add(cohort_id)
    if not cohort_ids:
        return {}
    return {
        cohort_id: _ConditionCohort(name=name, deleted=deleted)
        for cohort_id, name, deleted in Cohort.objects.filter(
            id__in=cohort_ids, team__project_id=project_id
        ).values_list("id", "name", "deleted")
    }


def _attach_live_experiments(flags: Sequence[FeatureFlag]) -> None:
    """Load the experiments that the serializer lists for each flag, in one query for all the flags. The experiments
    product owns the experiment model, so the flag queryset cannot prefetch them."""
    if not flags:
        return
    # The experiments facade imports this module, so a module-level import would be circular.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415

    experiments = experiments_api.live_experiments_by_flag([flag.id for flag in flags])
    for flag in flags:
        flag._active_experiments = experiments.get(flag.id, ())


def _attach_replication(flags: Sequence[FeatureFlag]) -> None:
    """Load the replication targets and replica sources that the serializer lists, one query each for the page."""
    sources = [flag for flag in flags if flag.is_replication_source]
    replica_of_ids = [flag.replica_of_id for flag in flags if flag.replica_of_id is not None]
    targets = replication_targets_by_flag([flag.pk for flag in sources]) if sources else {}
    replica_sources = replica_sources_by_id(replica_of_ids) if replica_of_ids else {}
    for flag in sources:
        flag._replication_targets = targets.get(flag.pk, [])
    for flag in flags:
        if flag.replica_of_id is not None:
            flag._replica_source = replica_sources.get(flag.replica_of_id)


def _live_experiments(flag: FeatureFlag) -> tuple[LinkedExperiment, ...]:
    if hasattr(flag, "_active_experiments"):
        return flag._active_experiments
    # The experiments facade imports this module, so a module-level import would be circular.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415

    return experiments_api.live_experiments_by_flag([flag.id]).get(flag.id, ())


class FeatureFlagListSerializer(serializers.ListSerializer):
    """Loads the experiments and the condition cohorts of every flag on a page, one query each, instead of one query
    per flag.

    The cohort ids live in each flag's JSON filters, so a queryset prefetch cannot select them. This is
    the only hook DRF gives that sees the whole page.
    """

    def to_representation(self, data: Any) -> Any:
        flags = list(data)
        assert isinstance(self.child, FeatureFlagSerializer)
        _attach_live_experiments(flags)
        _attach_replication(flags)
        self.child.context[CONDITION_COHORTS_CONTEXT_KEY] = _load_condition_cohorts(
            flags, self.child.context["project_id"]
        )
        try:
            return super().to_representation(flags)
        finally:
            self.child.context.pop(CONDITION_COHORTS_CONTEXT_KEY, None)


class _TeamDashboardIdField(serializers.PrimaryKeyRelatedField):
    """The id of a live dashboard of the serializer's team, checked through the dashboards facade.

    The validated value is the id, not a dashboard row. Without a `team_id` in the context, every id
    is rejected. Errors keep the codes and messages of `PrimaryKeyRelatedField`, because API clients
    read them: an id that is not a live dashboard of the team fails with `does_not_exist`.
    """

    def get_queryset(self) -> QuerySet[Any]:
        # DRF refuses a writable related field that has neither a queryset nor its own get_queryset.
        return super().get_queryset()

    def to_internal_value(self, data: object) -> int:
        if isinstance(data, bool) or not isinstance(data, int | float | str):
            self.fail("incorrect_type", data_type=type(data).__name__)
        try:
            dashboard_id = int(data)
        except ValueError:
            self.fail("incorrect_type", data_type=type(data).__name__)
        team_id = self.context.get("team_id")
        if not team_id or dashboards_api.unknown_dashboard_ids([dashboard_id], team_id=team_id):
            self.fail("does_not_exist", pk_value=data)
        return dashboard_id


class FeatureFlagReplicationTargetSerializer(serializers.Serializer):
    project_id = serializers.IntegerField(help_text="ID of the project the flag replicates to.")
    project_name = serializers.CharField(
        allow_null=True, help_text="Name of that project. Null when you can't access it."
    )
    status = serializers.ChoiceField(
        choices=FeatureFlagReplicaStatus.choices,
        help_text=(
            "pending until the first sync, synced, or failed (last_error says why). An edit to the replica in "
            "that project doesn't detach it: the next sync overwrites what replicates, and keeps that project's "
            "on/off and rollout."
        ),
    )
    replica_flag_id = serializers.IntegerField(
        allow_null=True,
        help_text="ID of the replica in that project, once the sync created it. Null when you can't access it.",
    )
    last_synced_at = serializers.DateTimeField(allow_null=True, help_text="When the replica last received this flag.")
    last_error = serializers.CharField(
        allow_null=True, help_text="Why the last sync to that project failed. Null when you can't access it."
    )
    replicated_parts = serializers.ListField(
        child=serializers.ChoiceField(choices=FeatureFlagReplicatedPart.choices),
        help_text="The parts of the flag that the replica in that project keeps in sync.",
    )


class FeatureFlagReplicaSourceSerializer(serializers.Serializer):
    flag_id = serializers.IntegerField(
        allow_null=True, help_text="ID of the flag this replica replicates. Null when you can't access its project."
    )
    flag_key = serializers.CharField(
        allow_null=True, help_text="Key of that flag. Null when you can't access its project."
    )
    project_id = serializers.IntegerField(help_text="ID of the project that flag is in.")
    project_name = serializers.CharField(
        allow_null=True, help_text="Name of that project. Null when you can't access it."
    )


class FeatureFlagReplicationPreviewQuerySerializer(serializers.Serializer):
    target_project_id = serializers.IntegerField(help_text="ID of the project to preview the replication to.")


class FeatureFlagReplicationPreviewFlagSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True, help_text="Description of the flag.")
    filters = serializers.DictField(help_text="Release conditions, variants and payloads.")


class FeatureFlagReplicationPreviewExistingSerializer(FeatureFlagReplicationPreviewFlagSerializer):
    id = serializers.IntegerField(help_text="ID of the flag with the same key in that project.")
    active = serializers.BooleanField(help_text="Whether that flag is on. Replication keeps it as it is.")


class FeatureFlagReplicationPreviewSerializer(serializers.Serializer):
    project_id = serializers.IntegerField(help_text="ID of the project.")
    existing_flag = FeatureFlagReplicationPreviewExistingSerializer(
        allow_null=True, help_text="The flag with the same key in that project now, or null when there is none."
    )
    replicated = FeatureFlagReplicationPreviewFlagSerializer(
        help_text="The flag in that project after the replication. Its conditions keep that project's rollout."
    )
    blockers = serializers.ListField(
        child=serializers.CharField(), help_text="Why the existing flag can't become a replica, if it can't."
    )


def _pop_replication_request(validated_data: dict) -> None:
    for field in REPLICATION_REQUEST_FIELDS:
        validated_data.pop(field, None)


def reachable_project_ids(
    req: request.Request | None, organization_id: object, project_ids: Iterable[int]
) -> frozenset[int] | None:
    """The projects of ``project_ids`` that the request's credential may reach, or None when it reaches them all."""
    candidates = set(project_ids)
    reachable = frozenset(pid for pid in candidates if credential_admits_team(req, pid, organization_id))
    return None if reachable == candidates else reachable


class FeatureFlagSerializer(
    TaggedItemSerializerMixin,
    EvaluationContextSerializerMixin,
    UserAccessControlSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    created_by = UserBasicSerializer(read_only=True)
    version = serializers.IntegerField(required=False, default=0)
    last_modified_by = UserBasicSerializer(read_only=True)

    # :TRICKY: Needed for backwards compatibility
    filters = serializers.DictField(source="get_filters", required=False)
    status = serializers.SerializerMethodField(
        help_text=(
            "Staleness classification: ACTIVE, STALE, ARCHIVED, DELETED or UNKNOWN. This is not the "
            "serving state. Read the `active` field for that. A disabled flag that is not archived or "
            "deleted reports ACTIVE, because disabled flags are not evaluated for staleness."
        )
    )

    ensure_experience_continuity = ClassicBehaviorBooleanFieldSerializer()
    has_enriched_analytics = ClassicBehaviorBooleanFieldSerializer()

    archived = serializers.BooleanField(
        required=False,
        help_text="Whether the flag is archived. Archived flags are hidden from the flag list by default and must be disabled (`active: false`).",
    )

    experiment_set = serializers.SerializerMethodField()
    experiment_set_metadata = serializers.SerializerMethodField()
    surveys: serializers.SerializerMethodField = serializers.SerializerMethodField()
    features: serializers.SerializerMethodField = serializers.SerializerMethodField()
    usage_dashboard: serializers.PrimaryKeyRelatedField = serializers.PrimaryKeyRelatedField(  # ty: ignore[invalid-assignment]
        read_only=True,
        allow_null=True,
        help_text=(
            "Legacy dashboard of saved usage insights for this flag, or null if it has none. "
            "Usage charts are on the flag's Usage tab. The API does not create these dashboards."
        ),
    )
    analytics_dashboards = _TeamDashboardIdField(many=True, required=False)
    is_used_in_replay_settings = serializers.SerializerMethodField()
    is_eligible_for_experiment = serializers.BooleanField(
        read_only=True,
        help_text=(
            "Whether this flag can back an experiment: multivariate with 2 to 20 variants, or, for a flag "
            "with rules, an experiment rule with 2 to 20 variants."
        ),
    )

    name = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="contains the description for the flag (field name `name` is kept for backwards-compatibility)",
    )
    can_edit = serializers.SerializerMethodField()

    CREATION_CONTEXT_CHOICES = FEATURE_FLAG_CREATION_CONTEXT_CHOICES
    creation_context = serializers.ChoiceField(
        choices=CREATION_CONTEXT_CHOICES,
        write_only=True,
        required=False,
        help_text="Indicates the origin product of the feature flag. Choices: 'feature_flags', 'experiments', 'surveys', 'early_access_features', 'web_experiments', 'product_tours'.",
    )
    _create_in_folder = serializers.CharField(required=False, allow_blank=True, write_only=True)

    replicate_to = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        write_only=True,
        max_length=MAX_REPLICATION_TARGETS,
        help_text=REPLICATE_TO_HELP,
    )
    replicated_parts = serializers.ListField(
        child=serializers.ChoiceField(choices=FeatureFlagReplicatedPart.choices),
        required=False,
        write_only=True,
        help_text=REPLICATED_PARTS_HELP,
    )
    take_over_existing_flags = serializers.BooleanField(
        required=False, write_only=True, help_text=TAKE_OVER_EXISTING_FLAGS_HELP
    )
    condition_ids = serializers.ListField(
        child=serializers.CharField(allow_null=True), required=False, allow_null=True, help_text=CONDITION_IDS_HELP
    )
    replication = serializers.SerializerMethodField(
        help_text="The projects this flag replicates to, with the state of each replica."
    )
    replica_of = serializers.SerializerMethodField(
        help_text="The flag this flag replicates in another project, or null when it isn't a replica."
    )

    class Meta:
        model = FeatureFlag
        list_serializer_class = FeatureFlagListSerializer
        fields = [
            "id",
            "name",
            "key",
            "filters",
            "deleted",
            "active",
            "archived",
            "created_by",
            "created_at",
            "updated_at",
            "version",
            "last_modified_by",
            "ensure_experience_continuity",
            "experiment_set",
            "experiment_set_metadata",
            "surveys",
            "features",
            "can_edit",
            "tags",
            "evaluation_contexts",
            "usage_dashboard",
            "analytics_dashboards",
            "has_enriched_analytics",
            "user_access_level",
            "creation_context",
            "is_remote_configuration",
            "has_encrypted_payloads",
            "status",
            "evaluation_runtime",
            "bucketing_identifier",
            "last_called_at",
            "_create_in_folder",
            "is_used_in_replay_settings",
            "is_eligible_for_experiment",
            "replicate_to",
            "replicated_parts",
            "take_over_existing_flags",
            "condition_ids",
            "replication",
            "replica_of",
        ]
        # Server-owned timestamps. Neither is declared above, so ModelSerializer would otherwise
        # build them as writable (`auto_now` makes `updated_at` read-only, but `created_at` only
        # carries a default and `last_called_at` is a plain column). A client could then overwrite
        # the usage telemetry staleness detection reads.
        read_only_fields = ["created_at", "last_called_at"]

    def get_can_edit(self, feature_flag: FeatureFlag) -> bool:
        from typing import cast

        from products.access_control.backend.facade.user_access_control import (
            AccessControlLevel,
            access_level_satisfied_for_resource,
        )

        user_access_level = self.get_user_access_level(feature_flag)
        return bool(
            user_access_level
            and access_level_satisfied_for_resource(
                "feature_flag", cast(AccessControlLevel, user_access_level), "editor"
            )
        )

    def _can_view_linked_project(self, project_id: int) -> bool:
        """Whether the reader may see a project that this flag replicates to or from. Reading the flag checks only
        the flag's own project, so the other project needs its own check, as the replication links API does."""
        visible: dict[int, bool] = self.context.setdefault(REPLICATION_VISIBLE_PROJECTS_CONTEXT_KEY, {})
        if project_id not in visible:
            visible[project_id] = can_view_linked_project(
                self.context.get("request"), project_id, self._write_team.organization_id
            )
        return visible[project_id]

    @extend_schema_field(FeatureFlagReplicationTargetSerializer(many=True))
    def get_replication(self, feature_flag: FeatureFlag) -> list[dict[str, Any]]:
        if not feature_flag.is_replication_source:
            return []
        targets = getattr(feature_flag, "_replication_targets", None)
        if targets is None:
            targets = replication_targets(feature_flag.pk)
        data = []
        for target in FeatureFlagReplicationTargetSerializer(targets, many=True).data:
            if not self._can_view_linked_project(target["project_id"]):
                target = {**target, "project_name": None, "replica_flag_id": None, "last_error": None}
            data.append(target)
        return data

    @extend_schema_field(FeatureFlagReplicaSourceSerializer(allow_null=True))
    def get_replica_of(self, feature_flag: FeatureFlag) -> dict[str, Any] | None:
        if feature_flag.replica_of_id is None:
            return None
        source = (
            feature_flag._replica_source
            if hasattr(feature_flag, "_replica_source")
            else replica_source(feature_flag.replica_of_id)
        )
        if source is None:
            return None
        data = dict(FeatureFlagReplicaSourceSerializer(source).data)
        if not self._can_view_linked_project(source.project_id):
            data.update({"flag_id": None, "flag_key": None, "project_name": None})
        return data

    def get_features(self, feature_flag: FeatureFlag) -> dict:
        from products.early_access_features.backend.api import MinimalEarlyAccessFeatureSerializer

        return MinimalEarlyAccessFeatureSerializer(feature_flag.features, many=True).data

    def get_surveys(self, feature_flag: FeatureFlag) -> dict:
        from products.surveys.backend.api.survey import SurveyAPISerializer

        return SurveyAPISerializer(feature_flag.surveys_linked_flag, many=True).data
        # ignoring type because mypy doesn't know about the surveys_linked_flag `related_name` relationship

    def get_is_used_in_replay_settings(self, feature_flag: FeatureFlag) -> bool:
        """Check if any team gates session recording on this flag, by linked flag or trigger group."""
        # Use annotated value if available (set by queryset annotation)
        if hasattr(feature_flag, "is_used_in_replay_settings_annotation"):
            return bool(feature_flag.is_used_in_replay_settings_annotation)
        # Return False if team is not available
        if not hasattr(feature_flag, "team") or feature_flag.team is None:
            return False
        # Fallback to database query if annotation is not available
        return teams_gating_replay_on_flag(feature_flag, key=feature_flag.key).exists()

    def _request_body(self) -> dict:
        # Service-layer callers may carry no body, and an endpoint that declares no request schema
        # can hand us a non-dict one (e.g. a JSON array posted to /experiments/:id/launch/).
        request = self.context.get("request")
        request_data = getattr(request, "data", None) if request else None
        return request_data if isinstance(request_data, dict) else {}

    def _is_stale_version_write(self) -> bool:
        # update() reads the version from the same body, so the check deferred here always runs there.
        version = self._request_body().get("version", -1)
        return self.instance is not None and version != -1 and version != (self.instance.version or 0)

    def _lock_flag_rows(
        self,
        own_ids: Collection[int],
        *filter_documents: object,
        include_stored: bool = False,
        with_dependents: bool = False,
    ) -> dict[int, FeatureFlag]:
        """Lock the flags being written, the flags they depend on and the flags that depend on them, in id order.

        Every writer takes these locks in the same order, so two writers cannot wait on each other. A writer
        that adds a dependency waits for a concurrent change to the dependency, and a change to a flag waits
        for a concurrent write that adds a dependent. Whichever runs second then reads the other's committed state.

        The dependencies come from `filter_documents` and, with `include_stored`, from the stored filters of the
        flags being written. A save that changes a flag's definition bumps the version of every flag that depends
        on it, so `with_dependents` locks those flags in the same pass. Locking them after the flag would let two
        writers each hold one row of a dependent and dependency pair while they wait for the other.

        A concurrent write can change the filters or the dependents of a row before this request locks it. After
        each pass the method reads them again from the locked rows and locks what it finds, until nothing new
        appears. Every read here uses the primary, because a replica can lag behind the commit that released a lock.
        """
        project_id = self.context["project_id"]
        manager = FeatureFlag.objects_including_soft_deleted.using(router.db_for_write(FeatureFlag))
        documents = [filters for filters in filter_documents if isinstance(filters, Mapping)]
        locked: dict[int, FeatureFlag] = {}
        absent: set[int] = set()
        own = set(own_ids)
        stored_documents_read: set[int] = set()
        if include_stored and own:
            # Reading the stored filters first lets the first pass lock the dependencies in id order with the flag itself.
            # The locked rows are read again below, so a concurrent change is still caught.
            documents.extend(
                filters
                for filters in manager.filter(id__in=own, team__project_id=project_id).values_list("filters", flat=True)
                if isinstance(filters, Mapping)
            )
        for _ in range(_MAX_LOCK_PASSES):
            wanted = own | {dependency for filters in documents for dependency in flag_dependency_ids(filters)}
            if with_dependents:
                for flag_id in own:
                    wanted |= dependent_flag_ids(flag_id, project_id)
            pending = wanted - locked.keys() - absent
            if not pending:
                break
            rows = (
                manager.select_for_update(of=("self",))
                .filter(id__in=pending, team__project_id=project_id)
                .order_by("id")
            )
            for row in rows:
                locked[row.pk] = row
            absent |= pending - locked.keys()
            if include_stored:
                for flag_id in own & locked.keys() - stored_documents_read:
                    stored_documents_read.add(flag_id)
                    if isinstance(locked[flag_id].filters, Mapping):
                        documents.append(locked[flag_id].filters)
        return locked

    def lock_and_check_activation(self, attrs: Mapping[str, JsonValue] | None = None) -> None:
        """Lock the flag and its stored dependencies, then check that the flag can evaluate them once it is back in use.

        `attrs` is the write that brings the flag back: turning it on by default, or restoring it from the trash.
        """
        attrs = attrs or {"active": True}
        instance = self.instance
        if instance is None or self._v2_write or not self._reactivates_flag(attrs, instance):
            return
        locked = self._lock_flag_rows([instance.pk], include_stored=True)
        self._validate_dependency_runtimes(dict(attrs), locked.get(instance.pk, instance))

    def lock_flags_with_dependencies(self, flag_ids: Sequence[int]) -> dict[int, FeatureFlag]:
        """Lock the flags, their stored dependencies and their dependents in id order, for a write that skips update()."""
        return self._lock_flag_rows(flag_ids, include_stored=True, with_dependents=True)

    @staticmethod
    def _reraise_deadlock(error: OperationalError) -> None:
        if getattr(error.__cause__, "sqlstate", None) == "40P01":
            raise Conflict("The feature flag was changed by another request at the same time. Please try again.")

    def _reactivates_flag(self, attrs: Mapping[str, JsonValue], instance: FeatureFlag) -> bool:
        enabling = attrs.get("active") is True and not instance.active
        # The cohort delete guard skips deleted and archived flags. Once a flag is neither, a writer
        # that skips this serializer can enable it. Survey resume is one such writer.
        returning = (instance.deleted or instance.archived) and not (
            attrs.get("deleted", instance.deleted) or attrs.get("archived", instance.archived)
        )
        return bool(enabling or returning)

    def _validate_reactivated_references(self, attrs: Mapping[str, JsonValue]) -> None:
        """Check stored references when a write turns the flag on or brings it back.

        Turning the flag on, including restoring a flag that comes back active, checks its flag
        dependencies and cohorts. Restoring a disabled flag or unarchiving a flag checks its cohorts.
        Empty filters retain stored targeting and bypass the reference checks in _validate_filters_inner,
        so treat them as omitted.
        """
        # A v2 document cannot be walked as v1; enabling one validates the stored document
        # strictly under the lock instead, and that validator admits no flag or cohort reference.
        if self.instance is None or self._checked_filter_cohorts or self._v2_write:
            return

        if not self._reactivates_flag(attrs, self.instance):
            return

        try:
            if attrs.get("active", self.instance.active):
                self._validate_dependency_formats(self.instance.filters or {}, traverse=True)
            validate_stored_cohort_references(self.instance, self.context.get("request"))
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"filters": exc.detail}) from exc

    def validate(self, attrs: dict) -> dict:
        """Validate feature flag creation/update including evaluation tag requirements."""
        # `filters` is declared with source="get_filters", so its absence means the request
        # omitted filters. A supplied-filters request runs the same check in _validate_filters_inner.
        if self.instance is not None and "get_filters" not in attrs and not self._v2_write:
            try:
                self._validate_stored_config_format()
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"filters": exc.detail}) from exc
        attrs = super().validate(attrs)

        if self._v2_write:
            self._reject_lossy_v2_request_json()
            if self.instance is None:
                self._validate_v2_create(attrs)
            else:
                echoed = self._drop_echoed_v2_fields(attrs)
                self._reject_unsupported_v2_operations(attrs, echoed)
                if attrs.get("deleted") is True:
                    attrs["active"] = False  # soft-deleting disables in the same write; no second step to forget

        # Run universal validations before any early returns so they always apply,
        # regardless of creation_context (surveys, etc.) or evaluation contexts.
        self._validate_device_bucketing_with_persist_auth(attrs)
        self._validate_encrypted_payloads_require_remote_config(attrs)
        self._validate_archived_flags_are_disabled(attrs)
        self._validate_reactivated_references(attrs)
        self._requested_bucketing = {
            field: attrs[field] for field in (*_BUCKETING_FIELDS, "active", "deleted") if field in attrs
        }
        # update() runs this check again on the row it locks, which another writer may have changed since.
        self._reject_unreadable_bucketing_change(attrs, cast(FeatureFlag | None, self.instance))
        self._reject_answer_change_under_restricted_dependents(attrs, cast(FeatureFlag | None, self.instance))
        # A stale write is checked in update(), after its unchanged stale fields are dropped.
        if not self._is_stale_version_write():
            self._validate_dependency_runtimes(attrs)
        self._validate_flag_limits()

        # Materialize the remote-config 100% rollout default here, before the approval gate runs in
        # create(), so a remote-config create trips the rollout policy instead of slipping past it.
        if self.instance is None:
            self._apply_remote_config_default_filters(attrs, filters_key="get_filters")
        # After the remote config default, so the planned condition IDs cover the condition it adds.
        self._plan_replication(attrs)

        request = self.context.get("request")
        if not request:
            return attrs

        # Note: for creation_context, we use initial_data since it's metadata not part of the model
        creation_context = self.initial_data.get("creation_context") if hasattr(self, "initial_data") else None

        # The context uses a lambda for lazy evaluation
        get_team = self.context.get("get_team")
        if not get_team:
            return attrs

        team = get_team()
        if not team:
            return attrs

        # A copy between projects carries the source flag's fields only, so the target's own
        # requirements cannot be met by the payload. The copy endpoint has always skipped them.
        if self.context.get("skip_team_flag_requirements"):
            return attrs

        self._validate_evaluation_contexts_requirement(attrs, team, creation_context)
        self._validate_tags_requirement(attrs, team, creation_context)

        return attrs

    def _validate_dependency_runtimes(self, attrs: dict, instance: Optional[FeatureFlag] = None) -> None:
        # The check reads only the dependencies this write adds, or all of them when the write changes the runtime
        # or turns the flag on. An edit to a flag that already holds a mismatched dependency therefore still saves,
        # and so does turning it off.
        if self._v2_write:
            return
        instance = instance or self.instance
        stored_runtime = instance.evaluation_runtime if instance is not None else None
        runtime = attrs.get("evaluation_runtime", stored_runtime)
        runtime_changed = instance is not None and _runtime(runtime) != _runtime(stored_runtime)

        if instance is not None and runtime_changed:
            # A dependent the caller cannot read is ignored, so the write reveals neither its runtime nor its existence.
            dependents = find_dependent_flags(instance)
            readable_ids = set(
                self._readable_flags(
                    FeatureFlag.objects.using(router.db_for_write(FeatureFlag)).filter(
                        id__in=[d.id for d in dependents], team__project_id=self.context["project_id"]
                    )
                ).values_list("id", flat=True)
            )
            broken_dependents = [
                dependent
                for dependent in dependents
                if dependent.id in readable_ids
                and not _runtime_supports_dependency(dependent.evaluation_runtime, runtime)
            ]
            if broken_dependents:
                raise serializers.ValidationError(
                    {
                        "evaluation_runtime": ErrorDetail(
                            f"Cannot make this flag evaluate {_describe_runtime(runtime)} because "
                            f"{len(broken_dependents)} flag(s) that evaluate elsewhere depend on it. Remove the "
                            f"dependency from those flags, or set this flag to evaluate {_RUNTIME_DESCRIPTIONS['all']}.",
                            code=DEPENDENCY_RUNTIME_MISMATCH,
                        )
                    }
                )

        stored_filters = (instance.filters if instance is not None else None) or {}
        stored_dependency_ids = set(flag_dependency_ids(stored_filters))
        checked_ids = set(flag_dependency_ids(attrs.get("get_filters", attrs.get("filters", stored_filters)) or {}))
        reactivating = (
            instance is not None
            and self._reactivates_flag(attrs, instance)
            and bool(attrs.get("active", instance.active))
        )
        stays_active = instance is None or bool(attrs.get("active", instance.active))
        if not ((runtime_changed and stays_active) or reactivating):
            checked_ids -= stored_dependency_ids
        if not checked_ids:
            return

        readable = list(
            self._readable_flags(
                FeatureFlag.objects.using(router.db_for_write(FeatureFlag)).filter(
                    id__in=checked_ids, team__project_id=self.context["project_id"]
                )
            )
            .only("id", "key", "evaluation_runtime")
            .order_by("key")
        )
        readable_ids = {dependency.id for dependency in readable}
        # A flag the caller cannot read looks missing. A stored dependency is skipped instead: the caller did not
        # add it and cannot act on it, so rejecting the write would block it with no way to fix it.
        if hidden_ids := checked_ids - readable_ids - stored_dependency_ids:
            raise _missing_dependency_error(min(hidden_ids))
        for dependency in readable:
            if _runtime_supports_dependency(runtime, dependency.evaluation_runtime):
                continue
            if dependency.id not in stored_dependency_ids:
                attr = "filters"
            else:
                attr = "evaluation_runtime" if runtime_changed else "active"
            message = (
                f"Cannot depend on flag (ID: {dependency.id}) because it evaluates "
                f"{_describe_runtime(dependency.evaluation_runtime)} and this flag evaluates "
                f"{_describe_runtime(runtime)}. Where flag {dependency.id} doesn't evaluate, this flag reads it "
                f"as false. Set flag {dependency.id} to evaluate {_RUNTIME_DESCRIPTIONS['all']}, or set this "
                f"flag to evaluate {_describe_runtime(dependency.evaluation_runtime)}."
            )
            raise serializers.ValidationError({attr: ErrorDetail(message, code=DEPENDENCY_RUNTIME_MISMATCH)})

    @functools.cached_property
    def _read_list_access(self) -> Optional[ListAccessFilter]:
        """The flags the caller may list in the write team's organization, read once per serializer.

        None for a system write, which has no caller to narrow for, and for a caller who may list every flag.
        """
        user = getattr(self.context.get("request"), "user", None)
        if user is None:
            return None
        team: Optional[Team]
        if "get_team" in self.context or "team_id" in self.context or self.instance is not None:
            team = self._write_team
        else:
            team = Team.objects.filter(project_id=self.context["project_id"]).order_by("id").first()
        return list_access_filter(
            user=user,
            team=team,
            resource="feature_flag",
        )

    def _readable_flags(self, queryset: QuerySet[FeatureFlag]) -> QuerySet[FeatureFlag]:
        """Narrow a flag queryset to the flags the caller can read, as the retrieve and keys endpoints do."""
        user = getattr(self.context.get("request"), "user", None)
        return _narrow_to_readable_flags(queryset, user, self._read_list_access)

    def _visible_flags(self, flags: list[FeatureFlag]) -> list[FeatureFlag]:
        readable_ids = set(
            self._readable_flags(
                FeatureFlag.objects.using(router.db_for_write(FeatureFlag)).filter(
                    id__in=[flag.id for flag in flags], team__project_id=self.context["project_id"]
                )
            ).values_list("id", flat=True)
        )
        return [flag for flag in flags if flag.id in readable_ids]

    def _replication_user(self) -> User | None:
        user = getattr(self.context.get("request"), "user", None)
        return user if isinstance(user, User) else None

    def _plan_replication(self, attrs: dict) -> None:
        """Check the save against the replication rules, before anything is written."""
        self._replication_plan: SourceSavePlan | None = None
        replicate_to = attrs.get("replicate_to")
        replicated_parts = attrs.get("replicated_parts")
        take_over = attrs.get("take_over_existing_flags", False)
        sent_condition_ids = attrs.pop("condition_ids", None)
        instance = self.instance
        # Only a flag that replicates has condition IDs, so other saves skip the replication reads.
        replicates = instance is not None and instance.condition_ids is not None
        if (
            self._v2_write
            or self.context.get(REPLICATION_SYNC_CONTEXT_KEY)
            or (replicate_to is None and not replicates)
        ):
            _pop_replication_request(attrs)
            return
        planned = self._fields_a_stale_save_writes(attrs)
        if "get_filters" in planned:
            filters = planned["get_filters"]
        else:
            # The condition IDs a client sent match the conditions it sent, which this save doesn't write.
            sent_condition_ids = None
            if instance is None:
                filters = {"groups": []}
            else:
                try:
                    filters = instance.v1_filters()
                except ConfigFormatError:
                    raise serializers.ValidationError({"replicate_to": CONFIG_VERSION_BLOCKER})

        def current(field: str, default: Any) -> Any:
            return planned.get(field, getattr(instance, field) if instance is not None else default)

        save = SourceSave(
            key=current("key", ""),
            name=current("name", ""),
            bucketing_identifier=current("bucketing_identifier", None),
            filters=filters if isinstance(filters, dict) else {"groups": []},
            replicate_to=replicate_to,
            take_over_existing_flags=take_over,
            condition_ids=sent_condition_ids,
            deleted=planned.get("deleted") is True,
            replicated_parts=replicated_parts,
            is_remote_configuration=current("is_remote_configuration", False),
            has_encrypted_payloads=current("has_encrypted_payloads", False),
            reachable_project_ids=reachable_project_ids(
                self.context.get("request"),
                self._write_team.organization_id,
                [
                    *(replicate_to or []),
                    *(target.project_id for target in (replication_targets(instance.pk) if instance else [])),
                ],
            ),
        )
        self._replication_plan = plan_source_save(
            instance.pk if instance is not None else None, save, team=self._write_team, user=self._replication_user()
        )
        if self._replication_plan.condition_ids is not None:
            attrs["condition_ids"] = self._replication_plan.condition_ids

    def _fields_a_stale_save_writes(self, attrs: dict) -> dict:
        """``attrs`` without the fields that update() drops from a stale save because they equal its
        ``original_flag``, so the replication plan checks the values the save writes."""
        original_flag = self._request_body().get("original_flag")
        if not self._is_stale_version_write() or not isinstance(original_flag, dict):
            return attrs
        return {
            field: value
            for field, value in attrs.items()
            if not _unchanged_from_original("filters" if field == "get_filters" else field, value, original_flag)
        }

    def _apply_replication(self, instance: FeatureFlag) -> None:
        plan = getattr(self, "_replication_plan", None)
        if plan is not None:
            apply_source_save(instance.pk, plan, user=self._replication_user())

    def _validate_evaluation_contexts_requirement(self, attrs: dict, team: Team, creation_context: str | None) -> None:
        """Enforce the team's "require evaluation contexts" setting."""
        # Survey flags are exempt from evaluation tag requirements
        # They are created automatically by the survey system and don't need manual tagging
        if creation_context == "surveys":
            return

        if not team.require_evaluation_contexts:
            return

        if not self._is_evaluation_contexts_feature_enabled():
            return

        evaluation_contexts = attrs.get("evaluation_contexts")

        # Branch on the instance rather than request.method, for the same reason as the tags check:
        # launching an experiment updates its flag with the real POST request that triggered it.
        if self.instance is None:
            if not evaluation_contexts:
                raise serializers.ValidationError(
                    "At least one evaluation context is required to create a new feature flag."
                )
        else:
            # Flags that already have evaluation contexts can't have them all removed,
            # but flags without contexts aren't required to add them on update (only on creation).
            if (
                hasattr(self.instance, "_prefetched_objects_cache")
                and "flag_evaluation_contexts" in self.instance._prefetched_objects_cache
            ):
                existing_context_count = len(self.instance.flag_evaluation_contexts.all())
            else:
                existing_context_count = self.instance.flag_evaluation_contexts.count()

            if existing_context_count > 0:
                if evaluation_contexts is not None and not evaluation_contexts:
                    raise serializers.ValidationError(
                        "Cannot remove all evaluation contexts. At least one evaluation context is required "
                        "because this flag already has evaluation contexts and the team requires them."
                    )

    def _validate_tags_requirement(self, attrs: dict, team: Team, creation_context: str | None) -> None:
        """Enforce the team's "require tags" setting."""
        if creation_context in TAG_REQUIREMENT_EXEMPT_CREATION_CONTEXTS:
            return

        if not team_requires_flag_tags(team.id):
            return

        tags = attrs.get("tags")
        named_tags = normalize_tag_names([tag for tag in tags or [] if isinstance(tag, str)])

        # Branch on the instance rather than request.method. Products that write a flag as a side
        # effect of their own request - launching an experiment, saving an early access feature,
        # editing a product tour - drive this serializer with the real POST request that triggered
        # them, and those updates carry no tags. Reading POST as "create" would reject them.
        if self.instance is None:
            if not named_tags:
                raise serializers.ValidationError({"tags": REQUIRE_TAGS_ON_CREATE_ERROR})
            return

        # Only block emptying a flag that already has tags. Flags that predate the setting stay
        # editable, so turning it on doesn't freeze the existing untagged ones. Normalize what the
        # flag already carries too: a blank tag row is not a tag on the way in, so it must not read
        # as one on the way out.
        if tags is not None and not named_tags and normalize_tag_names(current_tag_names(self.instance)):
            raise serializers.ValidationError({"tags": REQUIRE_TAGS_ON_UPDATE_ERROR})

    def _validate_device_bucketing_with_persist_auth(self, attrs):
        """Validate that persist across auth is not enabled with device ID bucketing"""
        # bucketing_identifier is nullable (CharField(null=True)), so we use a sentinel to
        # distinguish "field absent from PATCH" from "field explicitly set to null". A bare
        # `attrs.get(...) is None` fallback would otherwise treat an explicit null as missing
        # and validate against the stale instance value.
        bucketing_identifier = attrs.get("bucketing_identifier", _MISSING)
        ensure_experience_continuity = attrs.get("ensure_experience_continuity", _MISSING)

        if self.instance:
            if bucketing_identifier is _MISSING:
                bucketing_identifier = self.instance.bucketing_identifier
            if ensure_experience_continuity is _MISSING:
                ensure_experience_continuity = self.instance.ensure_experience_continuity

        # Prevent new combinations of device_id + ensure_experience_continuity=True
        if bucketing_identifier == "device_id" and ensure_experience_continuity is True:
            # Allow if this combination already existed (no change)
            if (
                self.instance
                and self.instance.bucketing_identifier == "device_id"
                and self.instance.ensure_experience_continuity is True
            ):
                pass  # Allow existing combination to be saved without changes
            else:
                raise serializers.ValidationError(
                    "Cannot enable 'persist across authentication steps' when using device ID bucketing. "
                    "These features are incompatible."
                )

    def _validate_archived_flags_are_disabled(self, attrs: dict) -> None:
        """An archived flag must be disabled — archived means "done for good", not paused."""
        # Resolve effective values: use incoming attrs, falling back to instance for updates
        archived = attrs.get("archived", getattr(self.instance, "archived", False) if self.instance else False)
        # On create, fall back to the model default (active=True)
        active = attrs.get("active", getattr(self.instance, "active", True) if self.instance else True)

        if not (archived and active):
            return

        # If this request set archived=True, the user is archiving an enabled flag;
        # otherwise they're enabling an already-archived flag.
        if attrs.get("archived"):
            raise serializers.ValidationError(
                "Cannot archive an enabled feature flag. Disable it first, or send active: false in the same request."
            )
        raise serializers.ValidationError("Cannot enable an archived feature flag. Unarchive it first.")

    def _validate_encrypted_payloads_require_remote_config(self, attrs: dict) -> None:
        """Encrypted payloads are only valid on remote configuration flags."""
        # Resolve effective values: use incoming attrs, falling back to instance for updates
        has_encrypted = attrs.get(
            "has_encrypted_payloads",
            getattr(self.instance, "has_encrypted_payloads", False) if self.instance else False,
        )
        is_remote = attrs.get(
            "is_remote_configuration",
            getattr(self.instance, "is_remote_configuration", False) if self.instance else False,
        )

        if has_encrypted and not is_remote:
            raise serializers.ValidationError("Encrypted payloads require the flag to be a remote configuration.")

    @staticmethod
    def _apply_remote_config_default_filters(validated_data: dict, filters_key: str) -> None:
        """Remote-config flags always resolve to a 100% rollout.

        Synthesize that default into ``validated_data`` so it is present *before* the approval gate
        inspects the change. Otherwise a remote-config create with no ``filters`` would skip the
        rollout (``feature_flag.update``) policy, and the 100% rollout would then be applied below
        the gate unapproved. ``filters_key`` is ``get_filters`` during serializer validation (the
        field's source) and ``filters`` once ``_update_filters`` has renamed it in ``create``.
        """
        if not validated_data.get("is_remote_configuration", False):
            return

        filters = validated_data.get(filters_key, {}) or {}
        groups = filters.get("groups", [])

        # If no groups exist, create one with 100% rollout
        if not groups:
            filters["groups"] = [{"properties": [], "rollout_percentage": 100, "variant": None}]
            validated_data[filters_key] = filters
        else:
            # If groups exist, update any with 0% or None rollout to 100%
            for group in groups:
                if group.get("rollout_percentage") in [0, None]:
                    group["rollout_percentage"] = 100

    def validate_key(self, value):
        instance = cast(Optional[FeatureFlag], self.instance)

        # Editing a flag without changing its key can never introduce a duplicate: the row already owns
        # this key. Skip the uniqueness read entirely in that case, so another flag in another team or
        # a lagging read replica can't produce a false "key already exists" error on an edit that never
        # touched the key. Genuine collisions on write are still caught by the "unique key for team" DB
        # constraint inside update()'s locked transaction.
        if instance is None or value != instance.key:
            unique_qs = FeatureFlag.objects.filter(key=value, team__project_id=self.context["project_id"])
            if instance is not None:
                unique_qs = unique_qs.exclude(pk=instance.pk)
            if unique_qs.exists():
                raise serializers.ValidationError("There is already a feature flag with this key.", code="unique")

        if not re.match(r"^[a-zA-Z0-9_-]+$", value):
            raise serializers.ValidationError(
                "Only letters, numbers, hyphens (-) & underscores (_) are allowed.",
                code="invalid_key",
            )

        return value

    def _validate_flag_limits(self) -> None:
        """Validate that the team has not exceeded its flag count limit."""
        check_flag_limits_for_team(
            team_id=self.context["team_id"],
            is_create=self.instance is None,
        )

    @functools.cached_property
    def _allow_realtime_backfilled(self) -> bool:
        """Lazily check whether realtime cohort flag targeting is enabled.

        This avoids a potentially expensive feature_enabled() call for flags that don't
        reference any cohort properties.
        """
        return is_realtime_cohort_flag_targeting_enabled(self.context["request"], team=self._write_team)

    def validate_filters(self, filters):
        # Metrics wrapper: one increment per rejected write. `rejected` means a switch-gated
        # tier raised, so the series answers "what does enforcement reject"; everything that
        # already rejected before this rollout lands in `rejected_preexisting`. `accepted` and
        # `bypassed` are counted at save time in create()/update().
        operation = "create" if self.instance is None else "update"
        try:
            return self._validate_filters_inner(filters, operation)
        except serializers.ValidationError:
            root = self.root if self.root is not None else self
            enforced = getattr(root, "_filters_enforced_rejection", False)
            _count_filters_write(
                operation, "rejected" if enforced else "rejected_preexisting", self.context.get("request")
            )
            raise

    def _validate_stored_config_format(self) -> None:
        if self.instance is None:
            return
        if detect_config_format(self.instance.filters).kind != "v1":
            raise serializers.ValidationError(
                "This flag's stored configuration cannot be updated through this API. Contact support.",
                code="unsupported_config_version",
            )

    # Whether _validate_filters_inner checked the cohorts of the request's filters. A form-encoded `filters`
    # value parses as empty and keeps the stored filters unchecked.
    _checked_filter_cohorts = False

    @functools.cached_property
    def _v2_write(self) -> bool:
        """Whether this write takes the config version 2 path.

        Every stored v2 row in the admitted family takes it (no encrypted payloads, no remote
        config), whatever its team: disabling and soft-deleting are the pilot's incident controls
        and must not depend on a writer flag. A create takes it only when its team is admitted with
        creation enabled and the request document says version 2, so a request that merely
        contains numeric 2 cannot reach it elsewhere. Which operations the path then accepts
        is decided by `_v2_limits`.
        """
        if self.instance is None:
            filters = self.initial_data.get("filters") if isinstance(self.initial_data, Mapping) else None
            team_id = self.context.get("team_id")
            return (
                isinstance(filters, Mapping)
                and team_id is not None
                and detect_config_format(filters).kind == "v2"
                and config_writes.v2_creation_enabled(team_id)
            )
        assert isinstance(self.instance, FeatureFlag)
        return (
            detect_config_format(self.instance.filters).kind == "v2"
            and not self.instance.has_encrypted_payloads
            and not self.instance.is_remote_configuration
        )

    @functools.cached_property
    def _v2_limits(self) -> ValidationLimits | None:
        """Trusted limits when this v2 write's team is admitted, else None.

        None on a stored v2 row means only the safety fields are open; None on a create means
        the v1 path and its reserved-discriminator rejection apply. Admission is the project's
        internal writes flag, evaluated once per serializer.
        """
        if not self._v2_write:
            return None
        team_id = self.instance.team_id if self.instance is not None else self.context["team_id"]
        return config_writes.v2_write_limits(team_id)

    @functools.cached_property
    def _write_team(self) -> Team:
        # Derived like the approval gate, instance fallback included, so a caller with no get_team context cannot skip the policy check.
        get_team = self.context.get("get_team")
        team = get_team() if get_team else None
        if team is not None:
            return team
        if self.instance is not None:
            return self.instance.team
        return Team.objects.get(pk=self.context["team_id"])

    def _unsupported_v2_fields(self, attrs: dict, allowed: frozenset[str]) -> set[str]:
        submitted = set(self.initial_data) if isinstance(self.initial_data, Mapping) else set()
        names = {"filters" if field == "get_filters" else field for field in attrs} | submitted
        # DRF drops unknown and read-only input fields; original_flag stays an ignored v1 compatibility field. The
        # rollback reason fields are request metadata that a version 2 write ignores, so a client may send them with
        # any edit.
        return names - allowed - {"original_flag"} - ROLLBACK_REASON_FIELDS

    def _resolve_v2_document(self, submitted: object, *, stored: Mapping[str, Any], flag_id: int | None) -> dict:
        """Resolve server-owned identity against ``stored`` and validate; the result is the exact document persisted."""
        limits = self._v2_limits
        assert limits is not None  # the caller admitted this write
        try:
            document = config_writes.resolve_identity(submitted, stored=stored)
            warnings = config_writes.review_update(document, stored=stored, limits=limits)
        except ConfigValidationError as exc:
            raise self._v2_validation_error(exc) from exc
        if warnings:
            # No response field carries these yet; the editor preview (PH-UI-FLAG) owns
            # surfacing them. Recording the codes keeps the detectors exercised meanwhile.
            logger.info(
                "feature_flag_v2_write_warnings",
                extra={"flag_id": flag_id, "codes": [warning.code for warning in warnings]},
            )
        return document

    def _validate_v2_create(self, attrs: dict) -> None:
        """Resolve and validate an admitted v2 create. The row is born disabled."""
        if attrs.get("active") is True:
            raise serializers.ValidationError(
                {
                    "active": "A flag with this configuration format is created disabled. Enable it in a separate request."
                },
                code="unsupported_config_version",
            )
        unsupported = self._unsupported_v2_fields(attrs, V2_CREATE_FIELDS)
        if unsupported:
            raise serializers.ValidationError(
                f"These fields cannot be set when creating this flag: {', '.join(sorted(unsupported))}.",
                code="unsupported_config_version",
            )
        self._reject_v2_approval_operations()
        attrs["active"] = False
        attrs["get_filters"] = self._resolve_v2_document(attrs["get_filters"], stored={}, flag_id=None)

    def _drop_echoed_v2_fields(self, attrs: dict) -> set[str]:
        """Remove every submitted value equal to the stored one and return their names.

        An echo is neither judged nor written: PUT must repeat `key`, and a soft delete from outside
        this serializer (the file-system trash) does not bump `version`, so a written
        `deleted: false` could undo one.
        """
        assert isinstance(self.instance, FeatureFlag)
        echoed = {
            field
            for field in attrs
            if field != "get_filters" and attrs[field] == getattr(self.instance, field, _MISSING)
        }
        for field in echoed:
            del attrs[field]
        return echoed

    def _reject_unsupported_v2_operations(self, attrs: dict, echoed: set[str]) -> None:
        """Deny everything about a v2 update that this milestone does not own.

        Disabling and soft-deleting need no admission; every other change needs the project's writes flag.
        Restoring a deleted row stays closed until a later task owns it.
        """
        admitted = self._v2_limits is not None
        unsupported = self._unsupported_v2_fields(attrs, V2_UPDATE_FIELDS if admitted else V2_SAFETY_FIELDS) - echoed
        if attrs.get("deleted") is False:
            unsupported.add("deleted")
        if attrs.get("active") is True and not admitted:
            unsupported.add("active")
        if unsupported:
            raise serializers.ValidationError(
                f"These fields cannot be updated on this flag: {', '.join(sorted(unsupported))}.",
                code="unsupported_config_version",
            )
        self._reject_v2_approval_operations()

    def _reject_v2_approval_operations(self) -> None:
        # PH-WRITE-APPROVAL owns approval application for v2. Until it exists, reject the
        # operation outright rather than let the gate create a pending request whose apply
        # path (replayed through this serializer with approval_apply set) is unsupported.
        if self.context.get("approval_apply"):
            raise serializers.ValidationError(
                "Approved changes cannot be applied to this flag.", code="unsupported_config_version"
            )
        self._reject_v2_approval_policy(self._write_team)

    def _reject_v2_approval_policy(self, team: Team) -> None:
        # Deliberately broader than the gate's own detect(): any enabled flag-write policy on
        # this team or its organization denies the write, because a v2 change that needs
        # approval has nowhere to go. Existence only, so PolicyEngine's precedence is irrelevant.
        # Before rollout the experiment policies are unenforced copies, so they deny nothing.
        action_keys = FLAG_WRITE_APPROVAL_ACTIONS if scope_by_owner_enabled(team.organization) else V2_APPROVAL_ACTIONS
        if (
            ApprovalPolicy.objects.enabled()
            .filter(organization_id=team.organization_id, action_key__in=action_keys)
            .filter(Q(team=team) | Q(team__isnull=True))
            .exists()
        ):
            raise serializers.ValidationError(
                "This flag cannot be written while an approval policy is enabled.",
                code="unsupported_config_version",
            )

    def _reject_lossy_v2_request_json(self) -> None:
        """Reject request bytes that repeat a key, before JSON normalization hides it.

        `json.loads` keeps the last of two duplicate keys, so bytes the Rust parser rejects
        would otherwise be validated and stored as a clean document. Scoped to the v2 path:
        v1 parsing, coercion and error behavior are untouched. Non-finite numbers and excess
        percentage precision need no ingress handling — the strict validator rejects both.
        """
        request = self.context.get("request")
        if not str(getattr(request, "content_type", "") or "").startswith("application/json"):
            return
        try:
            body = getattr(request, "body", b"")
        except (AttributeError, RawPostDataException):
            # A caller that already consumed the stream, or a request shim with no bytes at
            # all. Direct Python callers pass a parsed dict and cannot carry a duplicate key.
            return
        if not body:
            return
        try:
            config_writes.reject_duplicate_json_keys(body)
        except ConfigValidationError as exc:
            raise self._v2_validation_error(exc) from exc

    @staticmethod
    def _v2_validation_error(exc: ConfigValidationError) -> serializers.ValidationError:
        """Translate pure validation errors into this endpoint's error envelope.

        Keyed by each error's path in the handler's nested-key form (`filters.rules[0].value`
        becomes `filters__rules__0__value`, as for nested serializer errors), so the response's
        `attr` is that path and its `detail` the bare message, with the validator's code. The
        handler renders the first key, which is the validator's first error. The details never echo
        config values, seeds or metadata. An unknown field's path ends in the client's key name, which
        can itself read as a real field's path, so that error is keyed by `filters` and its path goes
        in the detail. An error with no path, such as a repeated key, renders with `attr: null`.
        """
        errors: dict[str, list[ErrorDetail]] = {}
        for error in exc.errors:
            if error.attr is None:
                attr, detail = api_settings.NON_FIELD_ERRORS_KEY, error.detail
            elif error.code == "unknown_field":
                attr, detail = "filters", f"{error.attr}: {error.detail}"
            else:
                attr, detail = re.sub(r"\[(\d+)\]", r"__\1", error.attr).replace(".", "__"), error.detail
            errors.setdefault(attr, []).append(ErrorDetail(detail, code=error.code))
        return serializers.ValidationError(errors)

    def _apply_v2_update(self, locked_instance: FeatureFlag, validated_data: dict, locked_version: int) -> None:
        """Enforce the v2 row-version token and resolve the final document under the lock.

        `FeatureFlag.version` is the row's concurrency counter, unrelated to
        `filters.version`. Unlike v1 it is required here and never merged: a stale v2
        replacement is a conflict even when its individual fields do not clash, because the
        document replaces the whole configuration.
        """
        # Use the submitted token: IntegerField coerces strings and defaults missing PUT
        # values, while facade callers' ServiceRequest.data contains no submitted fields.
        token = self.initial_data.get("version") if isinstance(self.initial_data, dict) else None
        if token is None:
            raise serializers.ValidationError({"version": "This field is required for this flag."}, code="required")
        if isinstance(token, bool) or not isinstance(token, int):
            raise serializers.ValidationError({"version": "Must be an integer."})
        if token != locked_version:
            raise Conflict(flag_version_conflict_message(token, locked_version))
        stored = locked_instance.filters or {}
        if "filters" in validated_data:
            validated_data["filters"] = self._resolve_v2_document(
                validated_data["filters"], stored=stored, flag_id=locked_instance.pk
            )
        elif validated_data.get("active") is True and not locked_instance.active:
            limits = self._v2_limits
            assert limits is not None  # enabling was admitted in validate()
            try:
                config_writes.validate_stored(stored, limits=limits)
            except ConfigValidationError as exc:
                raise self._v2_validation_error(exc) from exc

    def _validate_filters_inner(self, filters: Any, operation: str) -> Any:
        stored_filters = (self.instance.filters or {}) if self.instance is not None else {}
        if filters and detect_config_format(stored_filters).kind == "v2" and detect_config_format(filters).kind == "v1":
            # Writing version 1 filters would silently convert the flag, which nothing may do.
            hint = (
                "Send the complete version 2 document with version 2 and its rules, or leave filters out"
                if self._v2_limits is not None
                else "Its targeting can't be changed through the API yet. Leave filters out"
            )
            raise serializers.ValidationError(
                "This flag uses config version 2, so version 1 filters (groups, multivariate, payloads) "
                f"cannot be written to it. {hint} to change other fields.",
                code="v1_filters_on_v2_flag",
            )
        instance = cast(FeatureFlag | None, self.instance)
        stored_key = instance.key if instance is not None else None
        candidate_key = self._saved_flag_key()
        if instance is not None:
            restoring = instance.deleted and self._sent_deleted() is False
            candidate_key = _key_after_save(instance, candidate_key, restoring)
        self._targeting_checked_key = candidate_key
        self._reject_unreadable_targeting(filters, stored_filters, stored_key=stored_key, candidate_key=candidate_key)
        if self._v2_limits is not None:
            # An admitted v2 document passes through untouched (no v1 merge or normalization): a
            # create resolves and validates it in validate(), an update in update() under the lock.
            return filters

        # Unknown keys survive normalization during the validation rollout. Reserve the
        # config discriminator before that path can store an unsupported format.
        if "version" in filters:
            raise serializers.ValidationError(
                "filters.version is reserved. Remove it from the request.", code="reserved_config_version"
            )

        # Only a v1 document reaches this check, which runs on the raw request ahead of every validation tier, so the
        # rejection does not depend on the #50084 rollout switch. The v2 writer checks its own documents.
        reserved_key = reserved_variant_key(filters, held=set(variant_keys(stored_filters)))
        if reserved_key is not None:
            raise serializers.ValidationError(reserved_variant_key_message(reserved_key), code="reserved_variant_key")

        self._validate_stored_config_format()

        # An empty filters dict on an update carries no instruction, so the merged state is
        # the stored state and there is nothing to validate. Returning it untouched also
        # keeps normalization off flags the request never addressed: DRF hands DictField an
        # empty dict rather than "absent" for form-encoded requests, so a PATCH of just
        # `active` would otherwise rewrite stored filters. Creates still fall through, where
        # the empty-groups rule rejects them.
        if self.instance is not None and not filters:
            assert isinstance(self.instance, FeatureFlag)
            stored = copy.deepcopy(self.instance.filters or {})
            if self.instance.has_encrypted_payloads and stored.get("payloads"):
                # update() restores ciphertext for this sentinel without encrypting it again.
                stored["payloads"] = dict.fromkeys(stored["payloads"], REDACTED_PAYLOAD_VALUE)
            return stored
        self._checked_filter_cohorts = True

        # `filters` arrives as the raw request dict, so the structural tier runs once below,
        # on the merged state.
        fully_enforced = _all_filters_rules_are_enforced()
        source = _flag_write_source(self.context.get("request"))

        # A rule that only logs must never accept what the pre-enforcement validator rejected,
        # so the cache-poisoning class stays rejected throughout the rollout. Once every rule
        # is enforced the structural tier covers all of these and reports them with per-rule
        # codes instead of this guard's flat messages, so it would only shadow better errors.
        if not fully_enforced:
            try:
                _reject_serde_unsafe_filters(filters)
            except serializers.ValidationError:
                _count_filters_violations("serde_fidelity", operation, ["serde_fidelity"], source)
                raise

        # Updates validate and store the merged final state (#50084): incoming top-level keys
        # replace stored ones atomically, so `filters: {}` is a validated no-op and
        # `groups: []` an intentional clear-targeting request. Keyed on instance presence,
        # not request method: several callers drive partial updates under other methods
        # (e.g. experiment holdout detach runs under DELETE).
        if self.instance is not None:
            # mypy cannot tell that self.instance is a FeatureFlag
            assert isinstance(self.instance, FeatureFlag)
            stored_filters = self.instance.filters or {}
            merged = {**copy.deepcopy(stored_filters), **filters}
            # Stored encrypted payloads are ciphertext, not JSON: they would fail structural
            # validation below and, worse, get re-encrypted by update()'s reconciliation if
            # they flowed through the merge as if this request had sent them. When the
            # request doesn't replace payloads, validate the redacted sentinel instead;
            # update() swaps the stored ciphertext back in before saving.
            if self.instance.has_encrypted_payloads and "payloads" not in filters:
                stored_payloads = stored_filters.get("payloads") or {}
                if stored_payloads:
                    merged["payloads"] = dict.fromkeys(stored_payloads, REDACTED_PAYLOAD_VALUE)
        else:
            # deepcopy: the normalization below writes into the condition dicts, and on create
            # these are the request body's own objects.
            merged = copy.deepcopy(filters)

        # Size first: validating a 20MB filters object materializes a violation and a metric
        # increment per offending entry, so the cheap check has to come before that work
        # rather than after it. Re-checked post-normalization below, since normalizing
        # payloads changes the encoded size.
        self._reject_oversized_filters(merged)

        # Re-validate the merged state structurally: the stored side of the merge never went
        # through FeatureFlagFiltersField on this request, and the cross-field collectors
        # below are only safe on structurally valid input. For stored filters that predate
        # enforcement (#50084 leave-and-block), this blocks the first filters edit until the
        # violation is fixed; reads and non-filter updates of such flags are untouched.
        structural = FeatureFlagFiltersSerializer(
            data=merged,
            context={
                FLAG_ID_CONTEXT_KEY: getattr(self.instance, "id", None),
                PRESERVE_UNKNOWN_KEYS_CONTEXT_KEY: not fully_enforced,
            },
        )
        # A caller that declares the cleanup exemption sends the stored filters back with one
        # field changed, so the legacy keys below arrive from storage rather than from the
        # client. Dropping them would rewrite targeting the caller never touched, which is the
        # thing the exemption exists to prevent, so carry them across the structural pass.
        legacy_carryover = (
            {key: merged[key] for key in LEGACY_UNKNOWN_FILTER_KEYS if key in merged}
            if getattr(self.context.get("request"), "skip_opportunistic_filter_cleanup", False)
            else {}
        )

        structurally_valid = structural.is_valid()
        if structurally_valid:
            # Also normalizes the stored side (operator aliases, payload encoding, groups
            # default) and drops unknown keys, logging non-legacy ones.
            merged = {**structural.validated_data, **legacy_carryover}
        else:
            details = [
                ErrorDetail(f"{violation.path}: {violation.message}", code=violation.rule_id)
                for violation in flatten_structural_errors(structural.errors)
            ]
            _count_filters_violations("merged_structural", operation, [detail.code for detail in details], source)
            # Cross-field collectors trust structurally valid input, so they never run for this
            # write. Record that rather than leaving the stage silent: the flags this rollout is
            # about are mostly cross-field violators whose merged state fails structurally, so a
            # bare zero on the cross_field series would read as "none left to fix".
            _count_filters_violations("cross_field", operation, ["not_evaluated"], source)
            # Only the enforced rules reject, and only they are reported: a rule still rolling
            # out must not turn into a 400 by sharing a request with one that is enforced.
            enforced_details = [detail for detail in details if _filters_rule_is_enforced(detail.code)]
            if enforced_details:
                _mark_filters_enforced_rejection(self)
                raise serializers.ValidationError(enforced_details)
            _mark_filters_bypassed(self)
            filters_enforcement_logger.warning(
                "feature_flag_filters_enforcement_bypassed",
                stage="merged_structural",
                flag_id=getattr(self.instance, "id", None),
                error_count=len(details),
                errors=[
                    str(detail)[:MAX_LOGGED_ENFORCEMENT_ERROR_CHARS]
                    for detail in details[:MAX_LOGGED_ENFORCEMENT_ERRORS]
                ],
            )
            merged.setdefault("groups", [])

        # Only validate empty groups for new flag creation (POST), not updates (PUT/PATCH).
        # Locked #50084 asymmetry: existing flags may legitimately have empty groups (e.g.
        # temporarily during scheduled changes) and PATCH {"groups": []} is a deliberate
        # clear-targeting request — do not unify this with the update path in either direction.
        if self.context["request"].method == "POST" and not merged["groups"]:
            raise serializers.ValidationError("Feature flags must have at least one condition set (group).")

        # A running experiment reads its variants from this flag, so a save that drops any
        # of its variant keys (a rename counts: it's a drop plus an add) breaks the
        # experiment's exposure and results queries. Adding variants and changing rollout
        # percentages stay allowed — shipping a winner rolls out 100/0 without dropping
        # keys. Mirrors the deletion guard in update(): draft/stopped/completed experiments
        # don't block, so a flag can still be simplified once its experiment is over.
        # Checked on the merged state — partial updates that don't touch multivariate keep
        # the stored variants and pass through.
        if self.instance is not None:
            stored_keys = [
                v.get("key") for v in ((self.instance.filters or {}).get("multivariate") or {}).get("variants") or []
            ]
            merged_keys = {v.get("key") for v in (merged.get("multivariate") or {}).get("variants") or []}
            removed_keys = [k for k in stored_keys if k not in merged_keys]
            if removed_keys:
                running_experiments = [
                    exp for exp in self.instance.experiment_set.filter(deleted=False) if exp.is_running
                ]
                if running_experiments:
                    experiment_names = ", ".join(f'"{exp.name}" (ID: {exp.id})' for exp in running_experiments)
                    removed = ", ".join(f"'{k}'" for k in removed_keys)
                    raise serializers.ValidationError(
                        f"Cannot remove variant(s) {removed} from a feature flag that is linked to running "
                        f"experiment(s): {experiment_names}. Please stop the experiment(s) before removing variants."
                    )

        # The normalization and the two contextual checks below ran on every write before
        # enforcement, junk shapes and all, so they stay outside the structurally_valid gate:
        # a stored-violating flag in log-only mode must not slip a dependency cycle past them
        # or persist an unnormalized aggregation index. The dict filter keeps them tolerant of
        # the malformed groups the serde guard lets through.
        well_formed_groups = [condition for condition in merged["groups"] if isinstance(condition, dict)]

        # Normalize: distribute the flag-level aggregation_group_type_index to each
        # condition set that doesn't already have one, so every condition set
        # explicitly carries its aggregation mode (including None for person-aggregated).
        flag_level_aggregation = merged.get("aggregation_group_type_index")
        for condition in well_formed_groups:
            if "aggregation_group_type_index" not in condition:
                condition["aggregation_group_type_index"] = flag_level_aggregation

        # Derive the flag-level field from condition sets for backward compatibility.
        # If all condition sets share the same aggregation, use that; when mixed,
        # set to None since the evaluation engine reads per-condition aggregation.
        condition_aggregations = [c.get("aggregation_group_type_index") for c in well_formed_groups]
        if condition_aggregations:
            if all(a == condition_aggregations[0] for a in condition_aggregations):
                merged["aggregation_group_type_index"] = condition_aggregations[0]
            else:
                merged["aggregation_group_type_index"] = None

        # Check Early Access Feature constraint: no condition set can use group
        # aggregation if the flag is linked to an Early Access Feature.
        has_group_condition = any(c.get("aggregation_group_type_index") is not None for c in well_formed_groups)
        if (
            has_group_condition
            and self.instance is not None
            and hasattr(self.instance, "features")
            and self.instance.features.exists()
        ):
            raise serializers.ValidationError(
                "Cannot use group aggregation in any condition set when the flag is linked to an Early Access Feature."
            )

        # Circular dependency checks only apply to person-aggregated conditions
        # since flag-based property filters only work with person aggregation
        # The cycle walk checks target formats through _validate_flag_reference as it
        # resolves each edge. Group-only conditions skip that walk, so check them separately.
        has_person_condition = any(c.get("aggregation_group_type_index") is None for c in well_formed_groups)
        if has_person_condition:
            self._check_flag_circular_dependencies(merged)
        else:
            self._validate_dependency_formats(merged, traverse=True)

        if structurally_valid:
            # Cross-field tier (#50084): variant sums, key uniqueness, payload/variant
            # agreement, operator/value compatibility — see filters_validation.py.
            cross_field_violations = collect_cross_field_violations(merged)
            if cross_field_violations:
                _count_filters_violations(
                    "cross_field", operation, [violation.rule_id for violation in cross_field_violations], source
                )
                enforced_violations = [
                    violation for violation in cross_field_violations if _filters_rule_is_enforced(violation.rule_id)
                ]
                if enforced_violations:
                    _mark_filters_enforced_rejection(self)
                    raise serializers.ValidationError(
                        [
                            ErrorDetail(f"{violation.path}: {violation.message}", code=violation.rule_id)
                            for violation in enforced_violations
                        ]
                    )
                _mark_filters_bypassed(self)
                filters_enforcement_logger.warning(
                    "feature_flag_filters_enforcement_bypassed",
                    stage="cross_field",
                    flag_id=getattr(self.instance, "id", None),
                    error_count=len(cross_field_violations),
                    errors=[
                        f"{violation.path}: {violation.message}"[:MAX_LOGGED_ENFORCEMENT_ERROR_CHARS]
                        for violation in cross_field_violations[:MAX_LOGGED_ENFORCEMENT_ERRORS]
                    ],
                )

        # Collect existing regex patterns so we don't reject unchanged patterns on
        # PATCH — flags may contain regexes valid in fancy_regex/PG ARE but not Python re.
        existing_patterns: set[str] = set()
        if self.instance is not None:
            for g in (self.instance.filters or {}).get("groups", []) or []:
                for p in g.get("properties", []) or []:
                    if p.get("operator") in ("regex", "not_regex") and isinstance(p.get("value"), str):
                        existing_patterns.add(p["value"])

        cohort_conditions: list[_FlagFilterProperty] = []
        for located in _iter_flag_filter_properties(merged.get("groups")):
            if located.prop.get("operator") in ("regex", "not_regex"):
                pattern = located.prop.get("value")
                if isinstance(pattern, str) and pattern not in existing_patterns and not is_valid_regex(pattern):
                    raise serializers.ValidationError(f"{located.path}.value: invalid regex pattern")
            if located.prop.get("type") == "cohort":
                cohort_conditions.append(located)

        for initial_cohort in self._validate_condition_cohorts(cohort_conditions, merged, stored_filters):
            # Skipping static cohorts lets a snapshot cohort be used in a flag without an extra export step, even
            # when its inert criteria reference another cohort. See #65270.
            for cohort in cohorts_evaluated_for_flags(initial_cohort):
                behavioral_props = [
                    cohort_prop for cohort_prop in cohort.properties.flat if cohort_prop.type == "behavioral"
                ]
                # Gate on both signals: cohort.properties.flat parses each leaf into a
                # Property() object, so a leaf shape the parser doesn't recognize would
                # silently vanish from it and defeat this guard; _has_filter_type walks
                # the raw filters JSON instead, so it can't miss an unparsable leaf. But
                # _has_filter_type only reads `filters` — legacy cohorts that store their
                # condition in the deprecated `groups` field instead (see Cohort.properties)
                # would defeat *that* check, so behavioral_props still needs to cover them.
                if cohort._has_filter_type("behavioral") or behavioral_props:
                    _validate_behavioral_cohort_for_feature_flag(
                        cohort,
                        behavioral_props,
                        allow_realtime_backfilled=self._allow_realtime_backfilled,
                        request=self.context.get("request"),
                    )

        self._reject_oversized_filters(merged)

        return merged

    @functools.cached_property
    def _cohort_viewable(self) -> dict[int, bool]:
        """Whether the user can view each cohort that this write has looked up."""
        return {}

    def _added_hidden_cohort(self, filters: Mapping[str, Any], baseline: Mapping[str, Any]) -> int | None:
        """Return a cohort the user can't view that `filters` references more often than `baseline` does.

        A write may keep the references to such a cohort, but it may not add one. Changing the operator,
        the negation, or the aggregation of a reference counts as adding one.
        Saving a scheduled change or submitting a change request checked it against the member who saved it.
        The change applies without this check when it fires or when an approval applies it.
        """
        if self.context.get(SCHEDULED_FLAG_CHANGE_APPLY) or self.context.get(APPROVED_FLAG_CHANGE_REPLAY):
            return None
        added = _cohort_references(filters) - _cohort_references(baseline)
        unknown = {key[0] for key in added} - self._cohort_viewable.keys()
        if unknown:
            cohorts = _load_condition_cohort_objects(unknown, self.context["project_id"])
            viewable_ids = _viewable_cohort_ids(cohorts.values(), self.context.get("request"))
            # A missing cohort fails with its own error. This check counts it as viewable and does not look it up again.
            self._cohort_viewable.update({pk: pk not in cohorts or pk in viewable_ids for pk in unknown})
        return next((key[0] for key in added if self._cohort_viewable.get(key[0]) is False), None)

    def _recheck_cohort_references(self, locked: FeatureFlag, write: Mapping[str, Any]) -> None:
        """Repeat the hidden-cohort check against the locked row.

        Validation compares with the flag loaded before the lock. Another writer can remove a reference
        in between, and a write that resends it, or that keeps the stored filters, then adds it back.
        """
        if "filters" not in write:
            return
        cohort_id = self._added_hidden_cohort(write["filters"] or {}, locked.filters or {})
        if cohort_id is not None:
            raise serializers.ValidationError({"filters": _cohort_access_denied(cohort_id).detail})

    def _validate_condition_cohorts(
        self,
        cohort_conditions: list[_FlagFilterProperty],
        merged: Mapping[str, Any],
        stored_filters: Mapping[str, Any],
    ) -> list[Cohort]:
        """Return the cohort each cohort condition targets, or raise if a condition can't be saved."""
        if not cohort_conditions:
            return []
        cohorts_by_id = _load_condition_cohort_objects(
            [located.prop.get("value") for located in cohort_conditions], self.context["project_id"]
        )
        viewable_ids = _viewable_cohort_ids(cohorts_by_id.values(), self.context.get("request"))
        self._cohort_viewable.update({pk: pk in viewable_ids for pk in cohorts_by_id})
        # update() does not write the filters of a stale save that equal its `original_flag`'s, so they add
        # nothing. It also checks the filters it writes against the locked row.
        original_flag = self.initial_data.get("original_flag")
        unwritten = (
            self.instance is not None
            and _is_stale_save(self.initial_data.get("version", -1), self.instance.version)
            and isinstance(original_flag, dict)
            and _unchanged_from_original("filters", merged, original_flag)
        )
        added = None if unwritten else self._added_hidden_cohort(merged, stored_filters)
        if added is not None:
            raise _cohort_access_denied(added)
        return [
            _validate_cohort_reference(located.prop.get("value"), cohorts_by_id, viewable_ids)
            for located in cohort_conditions
        ]

    def reject_unreadable_schedule(self, serializer_data: Mapping[str, Any]) -> None:
        """Refuse a scheduled change to this flag that uses a property the member cannot read,
        or that adds a reference to a cohort the member cannot view.

        ``serializer_data`` is the payload as ``build_scheduled_change_serializer_data`` returns it.
        It refuses a payload that leaves restricted targeting unchanged too, because the payload fires against
        whatever targeting the flag has by then.
        """
        flag = self.instance
        assert flag is not None
        try:
            # The applier reads the status the way BooleanField does, so 1 and "true" turn the flag on too.
            turns_on = "active" in serializer_data and serializers.BooleanField().to_internal_value(
                serializer_data["active"]
            )
        except serializers.ValidationError:
            turns_on = False
        writes_filters = "filters" in serializer_data
        if not (turns_on or writes_filters):
            return
        if turns_on:
            # The flag may be off by the time this fires. This check runs on a scheduled turn-on whatever the flag's state is now.
            keys = self._unreadable_keys(flag.filters, flag.key)
            if keys:
                raise _restricted_flag_change_error(keys, "whether it is on")
        # A turn-on or a targeting write changes the answers that dependent flags match on. This check covers both
        # whatever the flag looks like now, because the flag can change before the schedule fires.
        if not self._can_read_every_targeting_property():
            self._reject_restricted_dependents(_transitive_dependent_flags(flag))
        if not writes_filters:
            return
        # The cohort lookups below run one query for each id. The size limit bounds how many run.
        self._reject_oversized_filters(serializer_data["filters"])
        # The schedule fires without checking view access, so it may not add a missing cohort that a later cohort could take the id of.
        added_ids = {
            key[0] for key in _cohort_references(serializer_data["filters"]) - _cohort_references(flag.filters or {})
        }
        added_cohorts = _load_condition_cohort_objects(added_ids, flag.team.project_id)
        viewable_ids = _viewable_cohort_ids(added_cohorts.values(), self.context.get("request"))
        hidden_ids = added_cohorts.keys() - viewable_ids
        if hidden_ids:
            raise _cohort_access_denied(min(hidden_ids))
        for cohort_id in added_ids:
            _validate_cohort_reference(cohort_id, added_cohorts, viewable_ids)
        self._reject_unreadable_targeting(
            # The builder only returns filters for a config version 1 flag, so the guarded v1 read cannot raise.
            serializer_data["filters"],
            flag.v1_filters(),
            stored_key=flag.key,
            candidate_key=flag.key,
            allow_unchanged=False,
        )

    def _reject_unreadable_targeting(
        self,
        filters: Mapping[str, Any],
        stored: Mapping[str, Any],
        *,
        stored_key: str | None,
        candidate_key: str | None,
        allow_unchanged: bool = True,
    ) -> None:
        """Refuse targeting that uses a person or group property the requesting member cannot read.

        A member who can't read a property could otherwise learn its values from whether the flag
        matches a person. That member can still save a flag that already targets such a property
        when its targeting is unchanged, so edits to its name or payloads keep working. The member
        can also save a change that removes every such property. Any other targeting change fails,
        because new conditions around a stored restricted condition can make the flag's answer for
        one person depend on that property alone. Pass ``allow_unchanged=False`` for a
        write that lands later, because the flag's targeting can change before it does.
        """
        if not self._property_restrictions_apply():
            return
        candidate = _filters_after_write(filters, stored)
        if not any(_targeting_property_filters(candidate, candidate_key)) or (
            allow_unchanged and _same_targeting(candidate, stored)
        ):
            return

        candidate_keys = self._unreadable_keys(candidate, candidate_key)
        if not candidate_keys:
            return
        if self._unreadable_keys(stored, stored_key):
            raise _restricted_flag_change_error(candidate_keys, "its targeting")
        raise serializers.ValidationError(
            f"You don't have access to these properties, so release conditions can't use them: "
            f"{', '.join(sorted(candidate_keys))}. Remove them, or ask someone with access to add them.",
            code="restricted_property",
        )

    def _reject_unreadable_bucketing_change(self, data: Mapping[str, Any], instance: FeatureFlag | None) -> None:
        """Refuse turning on or rebucketing a flag while its conditions use a property the member cannot read.

        A disabled or deleted flag answers nothing, so turning it on makes its targeting queryable. The flag key
        and the bucketing settings decide which users a rollout percentage includes, so a member could change
        them to make the flag's answer for one person depend on that property.
        """
        if instance is None:
            return
        filters = data.get("get_filters", data.get("filters", instance.filters)) or {}
        turned_on = data.get("active") is True and not instance.active
        restored_on = data.get("deleted") is False and instance.deleted and data.get("active", instance.active) is True
        if turned_on or restored_on:
            keys = self._unreadable_keys(filters, _key_after_save(instance, data.get("key"), restored_on))
            if keys:
                raise _restricted_flag_change_error(keys, "whether it is on")
        # A deleted flag bucketed under its key without the tombstone, so restoring that key changes nothing.
        before = {field: getattr(instance, field) for field in _BUCKETING_FIELDS} | {
            "key": instance.key_without_tombstone()
        }
        if any(
            field in data and normalize(data[field]) != normalize(before[field])
            for field, normalize in _BUCKETING_FIELDS.items()
        ):
            self._reject_unreadable_key_change(filters, before["key"], data.get("key", before["key"]))

    def _reject_answer_change_under_restricted_dependents(
        self, data: Mapping[str, Any], instance: FeatureFlag | None
    ) -> None:
        """Refuse a change to a flag's answers while an active flag that depends on it uses an unreadable property.

        A dependent flag matches on this flag's answer. A change to this flag's targeting, bucketing, evaluation
        runtime, or evaluation contexts, or turning it on, can make the dependent flag's answer for one person depend
        on that property alone. The flags service answers false for a dependency that the request's runtime or
        contexts exclude.
        """
        if instance is None or data.get("deleted") is True or not self._property_restrictions_apply():
            return
        stored = instance.filters or {}
        sent_filters = data.get("get_filters", data.get("filters"))
        sent_contexts = data.get("evaluation_contexts")
        answers_change = (
            (data.get("active") is True and not instance.active)
            or (data.get("deleted") is False and instance.deleted)
            or (sent_filters is not None and not _same_targeting(_filters_after_write(sent_filters, stored), stored))
            or ("evaluation_runtime" in data and (data["evaluation_runtime"] or "all") != instance.evaluation_runtime)
            or any(
                field in data and normalize(data[field]) != normalize(getattr(instance, field))
                for field, normalize in _BUCKETING_FIELDS.items()
            )
        )
        if not answers_change and sent_contexts is None:
            return
        if self._can_read_every_targeting_property():
            return
        dependents = _transitive_dependent_flags(instance)
        if not dependents:
            return
        if not answers_change and (
            not self._is_evaluation_contexts_feature_enabled()
            or set(normalize_context_names(sent_contexts or []))
            == set(instance.flag_evaluation_contexts.values_list("evaluation_context__name", flat=True))
        ):
            return
        self._reject_restricted_dependents(dependents)

    def _reject_restricted_dependents(self, dependents: list[FeatureFlag]) -> None:
        """Refuse the change when any of ``dependents`` targets a property the requesting member cannot read."""
        keys = set().union(*(self._unreadable_keys(dependent.filters or {}, dependent.key) for dependent in dependents))
        if keys:
            raise serializers.ValidationError(
                "Flags that depend on this flag use properties you don't have access to. "
                "Ask someone with access to make this change.",
                code="restricted_property",
            )

    def _recheck_property_access_under_lock(
        self,
        instance: FeatureFlag,
        locked_instance: FeatureFlag,
        validated_data: Mapping[str, Any],
        evaluation_contexts: list[str] | None,
    ) -> None:
        """Run the property access checks again against the locked row, which another write may have changed."""
        deleting = validated_data.get("deleted") is True
        # validate() sets _requested_bucketing. Only the bucketing values the client sent count. The conflict
        # check in update() drops a stale echo.
        bucketing_change = {
            field: value
            for field, value in getattr(self, "_requested_bucketing", {}).items()
            if field in validated_data and validated_data[field] == value
        }
        # A restore sets the key itself. A soft delete sets it too. A deleted flag evaluates nothing.
        if "key" in validated_data and not deleting:
            bucketing_change["key"] = validated_data["key"]
        if "filters" in validated_data:
            bucketing_change["filters"] = validated_data["filters"]
        self._reject_unreadable_bucketing_change(bucketing_change, locked_instance)
        answer_change = dict(bucketing_change)
        if "evaluation_runtime" in validated_data:
            answer_change["evaluation_runtime"] = validated_data["evaluation_runtime"]
        if evaluation_contexts is not None:
            answer_change["evaluation_contexts"] = evaluation_contexts
        self._reject_answer_change_under_restricted_dependents(answer_change, locked_instance)

        if "filters" not in validated_data or deleting or not self._property_restrictions_apply():
            return
        # Validation checked the targeting against the row that update() read before it took the lock. When a
        # concurrent write changed the stored targeting or the key, check the filters this save writes against
        # the locked row.
        # _validate_filters_inner sets _targeting_checked_key only when the request sends filters.
        final_key = validated_data.get("key", locked_instance.key)
        if final_key != getattr(self, "_targeting_checked_key", final_key) or not _same_targeting(
            locked_instance.filters or {}, instance.filters or {}
        ):
            self._reject_unreadable_targeting(
                validated_data["filters"],
                locked_instance.filters or {},
                stored_key=locked_instance.key,
                candidate_key=final_key,
            )

    def _reject_unreadable_key_change(self, filters: Mapping[str, Any], *flag_keys: str) -> None:
        """Refuse a bucketing change to a flag whose targeting, read under any of ``flag_keys``, uses an unreadable property."""
        keys = set().union(*(self._unreadable_keys(filters, flag_key) for flag_key in set(flag_keys)))
        if keys:
            raise _restricted_flag_change_error(keys, "its key or bucketing settings")

    def _saved_flag_key(self) -> str | None:
        """The key in the request body as the key field would save it, or None when it sends none or an invalid one."""
        raw = self.initial_data.get("key") if isinstance(self.initial_data, Mapping) else None
        if raw is None:
            return None
        try:
            return self.fields["key"].to_internal_value(raw)
        except serializers.ValidationError:
            return None

    def _unreadable_keys(self, filters: Mapping[str, Any], flag_key: str | None) -> set[str]:
        """Property keys in the targeting of ``filters`` that the requesting member cannot read."""
        if not self._property_restrictions_apply():
            return set()
        props = list(_targeting_property_filters(filters, flag_key))
        if not props or (restricted := self._restricted_property_names) is None:
            return set()
        return {prop.key for prop in props if prop.is_restricted(restricted)}

    def _sent_deleted(self) -> bool | None:
        """The request's deleted value parsed as the deleted field parses it. A field validator can't read the validated value."""
        if not isinstance(self.initial_data, Mapping) or "deleted" not in self.initial_data:
            return None
        try:
            return self.fields["deleted"].to_internal_value(self.initial_data["deleted"])
        except serializers.ValidationError:
            return None

    def _can_read_every_targeting_property(self) -> bool:
        try:
            restricted = self._restricted_property_names
        except serializers.ValidationError:
            # A member who left the organization has unknown restrictions. _unreadable_keys raises the refusal.
            return False
        return restricted is None or not (restricted.person or any(restricted.group.values()))

    def _property_restrictions_apply(self) -> bool:
        if self.context.get(APPROVED_FLAG_CHANGE_REPLAY):
            # The requester's write ran these checks before the gate turned it into a change request.
            return False
        if self.context.get(SCHEDULED_FLAG_CHANGE_APPLY):
            return False
        return not getattr(self.context.get("request"), "is_system", False)

    @functools.cached_property
    def _restricted_property_names(self) -> RestrictedPropertyNames | None:
        """The property names the requesting member cannot read, or None when the serializer has no team."""
        team_id = self.instance.team_id if self.instance is not None else self.context.get("team_id")
        if team_id is None:
            # Only a serializer built for validation alone lacks a team. That serializer can't save a flag.
            return None
        request_user = getattr(self.context.get("request"), "user", None)
        user = cast(User, request_user) if request_user is not None and request_user.is_authenticated else None
        try:
            restrictions = get_restricted_properties_with_group_type_index_for_team(user=user, team_id=team_id)
        except UserNotOrganizationMemberError:
            # A write on behalf of someone who left the organization has no rules of their own to check.
            # The default rules alone would grant more than they had.
            raise serializers.ValidationError(
                "The member who made this change is no longer in the organization, so it can't change targeting "
                "that uses person or group properties.",
                code="restricted_property",
            )
        return split_restricted_property_names(restrictions)

    def _reject_oversized_filters(self, filters: Any) -> None:
        filter_size = calculate_filter_size_bytes(filters)
        per_flag_limit = settings.MAX_FEATURE_FLAG_FILTER_SIZE_BYTES

        if filter_size > per_flag_limit:
            raise serializers.ValidationError(
                f"Feature flag filters exceed maximum size of {format_bytes(per_flag_limit)}. "
                f"Current size: {format_bytes(filter_size)}. "
                f"Please simplify conditions or reduce payload sizes."
            )

    def _validate_dependency_formats(
        self, filters: Mapping[str, JsonValue], *, traverse: bool = False, flag_id: int | None = None
    ) -> None:
        try:
            if traverse:
                validate_dependency_formats(
                    filters, project_id=self.context["project_id"], readable=self._readable_flags
                )
            else:
                require_v1_config(filters)
        except ConfigFormatError as exc:
            if isinstance(exc, DependencyConfigFormatError):
                flag_id = exc.flag_id
            dependency = f"Flag dependency with ID {flag_id}" if flag_id is not None else "A flag dependency"
            raise serializers.ValidationError(
                f"{dependency} uses an unsupported configuration format. Remove this dependency to continue.",
                code="unsupported_dependency_config_version",
            ) from exc

    def _validate_flag_reference(self, flag_reference, *, required: bool, stored: bool = False) -> Optional[str]:
        """Validate a flag reference and return the referenced flag's key.

        A flag the caller cannot read, or that does not exist, is an error when ``required`` (a dependency this
        write adds) and is skipped otherwise (a stored reference). Both cases skip alike, so a caller cannot tell a
        hidden flag from a deleted one.
        """
        flag_id = parse_flag_reference(flag_reference)
        if flag_id is None:
            # A stored reference written before this check cannot be repaired by an edit that rejects it.
            # Respelling a stored reference is a new reference, because the dependents queries cannot match it.
            if stored and not required:
                return None
            raise serializers.ValidationError(
                f"Flag dependencies must reference flag IDs (integers), not flag keys. "
                f"Invalid reference: '{flag_reference}'"
            )

        queryset = FeatureFlag.objects.filter(id=flag_id, team__project_id=self.context["project_id"])
        try:
            flag = self._readable_flags(queryset).get()
        except FeatureFlag.DoesNotExist:
            # A reference below the first hop is not stored on this flag, and a missing target breaks every flag
            # above it. A target the caller cannot read is skipped, because the flag still evaluates it.
            if required or (not stored and not queryset.exists()):
                raise _missing_dependency_error(flag_id)
            return None

        if not flag.active:
            raise serializers.ValidationError(
                f"Cannot create dependency on disabled flag '{flag.key}' (ID: {flag_id}). "
                f"Flag dependencies must reference active flags only."
            )

        self._validate_dependency_formats(flag.filters, flag_id=flag_id)
        return flag.key

    def _get_properties_from_filters(self, filters: dict, property_type: PropertyFilterType | None = None):
        """
        Extract properties from filters by iterating through groups.

        Args:
            filters: The filters dictionary containing groups
            property_type: Optional filter by property type (e.g., 'flag', 'cohort')

        Yields:
            Property dictionaries matching the criteria
        """
        for group in filters.get("groups", []):
            for prop in group.get("properties", []):
                if property_type is None or prop.get("type") == property_type:
                    yield prop

    def _get_group_key_properties_from_filters(self, filters: dict):
        """Extract $group_key properties from group-type filters."""
        return [
            prop
            for prop in self._get_properties_from_filters(filters, PropertyFilterType.GROUP)
            if prop.get("key") == "$group_key"
        ]

    def _extract_flag_dependencies(
        self,
        filters,
        *,
        added_ids: AbstractSet[int] = frozenset(),
        stored_references: AbstractSet[str] = frozenset(),
    ) -> set[str]:
        """Extract flag dependency keys from filters, skipping stored references the caller cannot read.

        A reference in ``added_ids`` must point at a flag the caller can read.
        """
        dependencies = set()
        for flag_prop in self._get_properties_from_filters(filters, PropertyFilterType.FLAG):
            flag_reference = flag_prop.get("key")
            if flag_reference:
                flag_key = self._validate_flag_reference(
                    flag_reference,
                    required=parse_flag_reference(flag_reference) in added_ids,
                    stored=str(flag_reference) in stored_references,
                )
                if flag_key is not None:
                    dependencies.add(flag_key)
        return dependencies

    def _check_flag_circular_dependencies(self, filters):
        """Check for circular dependencies in feature flag conditions."""

        current_flag_key = getattr(self.instance, "key", None) if self.instance else self.initial_data.get("key")
        if not current_flag_key:
            return

        # Only dependencies this write adds must be readable. A hidden stored dependency must not fail the
        # active or format checks, but the cycle walk still refuses a cycle through it.
        stored_filters = (self.instance.filters if self.instance is not None else None) or {}
        added_ids = set(flag_dependency_ids(filters)) - set(flag_dependency_ids(stored_filters))
        project_flags = FeatureFlag.objects.filter(team__project_id=self.context["project_id"])

        def unchecked_dependency_keys(flag_filters: dict, checked_keys: set[str]) -> set[str]:
            dependency_ids = set(flag_dependency_ids(flag_filters))
            if len(dependency_ids) == len(checked_keys):
                return set()
            return set(
                project_flags.filter(id__in=dependency_ids).exclude(key__in=checked_keys).values_list("key", flat=True)
            )

        stored_references = {str(reference) for reference in flag_dependency_references(stored_filters) if reference}
        flag_dependencies = self._extract_flag_dependencies(
            filters, added_ids=added_ids, stored_references=stored_references
        )
        hidden_dependencies = unchecked_dependency_keys(filters, flag_dependencies)
        if not flag_dependencies and not hidden_dependencies:
            return

        # Check for self-reference
        if current_flag_key in flag_dependencies:
            raise serializers.ValidationError(f"Feature flag '{current_flag_key}' cannot depend on itself")

        # A flag that is hidden, or that is reached only through a hidden flag, skips the active and format
        # checks because their messages would name it or reveal the hidden flag's dependencies.
        def has_cycle(flag_key, path, checked):
            if flag_key in path:
                if not checked:
                    raise serializers.ValidationError(
                        "Circular dependency detected. Remove this dependency to continue."
                    )
                cycle_path = [*path[path.index(flag_key) :], flag_key]
                cycle_display = " → ".join(cycle_path)
                raise serializers.ValidationError(f"Circular dependency detected: {cycle_display}")

            try:
                flag = project_flags.get(key=flag_key)
            except FeatureFlag.DoesNotExist:
                return  # Non-existent flags have no dependencies
            flag_filters = flag.filters or {}
            checked_deps = self._extract_flag_dependencies(flag_filters) if checked else set()
            for dep_key in checked_deps:
                has_cycle(dep_key, [*path, flag_key], checked=True)
            for dep_key in unchecked_dependency_keys(flag_filters, checked_deps):
                has_cycle(dep_key, [*path, flag_key], checked=False)

        for dep_flag_key in flag_dependencies:
            has_cycle(dep_flag_key, [current_flag_key], checked=True)
        for dep_flag_key in hidden_dependencies:
            has_cycle(dep_flag_key, [current_flag_key], checked=False)

    def _free_key_held_by_soft_deleted_flags(self, key: str, exclude_pk: int | None = None) -> None:
        # The (team, key) unique constraint spans soft-deleted rows, so we must
        # clear any tombstone holding `key`. Hard-delete first; if an FK blocks
        # it (Experiment uses RESTRICT, EarlyAccessFeature uses PROTECT), rename
        # the tombstone instead — same scheme as the soft-delete update path.
        # Only safe when no active dependent references it; re-check that
        # invariant and error clearly if violated.
        #
        # `teams_gating_replay_on_flag` reads `flag.team.project_id` below. That lazy load
        # inherits `TeamManager`'s deferrals. `select_related("team")` builds its own projection
        # and pulls the deprecated taxonomy columns once per row.
        soft_deleted_qs = FeatureFlag.objects_including_soft_deleted.filter(
            key=key,
            team__project_id=self.context["project_id"],
            deleted=True,
        )
        if exclude_pk is not None:
            soft_deleted_qs = soft_deleted_qs.exclude(pk=exclude_pk)

        for flag in soft_deleted_qs:
            if teams_gating_replay_on_flag(flag, key=flag.key).exists():
                # Hard-deleting fires no save, so nothing relinks the teams gating replay on
                # this tombstone and they keep the key the new flag is about to claim. Rename
                # instead and `relink_teams_on_key_change` moves them onto the tombstone. The
                # blocker check still runs first: renaming a flag an active dependent references
                # would silently break that dependent, whether or not a team gates replay on it.
                self._raise_if_key_reuse_blocked(flag)
                flag.key = flag.tombstoned_key()
                flag.save(update_fields=["key"])
                continue
            try:
                flag.delete()
            except (deletion.RestrictedError, deletion.ProtectedError):
                self._raise_if_key_reuse_blocked(flag)
                flag.key = flag.tombstoned_key()
                flag.save(update_fields=["key"])

    def _raise_if_key_reuse_blocked(self, flag: FeatureFlag) -> None:
        # An active dependent (Experiment via RESTRICT, EarlyAccessFeature via PROTECT) means the
        # tombstone can't be freed without silently breaking that dependent, so refuse the reuse.
        blockers = []
        active_experiment_ids = list(flag.experiment_set.filter(deleted=False).values_list("id", flat=True))
        if active_experiment_ids:
            blockers.append(f"active experiment(s) with ID(s): {', '.join(map(str, active_experiment_ids))}")
        eaf_count = flag.features.count()
        if eaf_count:
            blockers.append(f"{eaf_count} early access feature(s)")
        if blockers:
            raise exceptions.ValidationError(
                f"Cannot reuse key '{flag.key}': a soft-deleted flag with this key is still "
                f"referenced by {' and '.join(blockers)}. Please contact support."
            )

    def _reraise_duplicate_key_violation(self, exc: IntegrityError) -> NoReturn:
        # The "unique key for team" DB constraint is the authoritative guard on key
        # uniqueness. A concurrent create or rename can slip a duplicate in between the
        # unlocked validate_key read and the write; translate that constraint violation
        # into the same clean field error instead of surfacing a 500.
        if "unique key for team" in str(exc):
            raise serializers.ValidationError(
                {"key": [exceptions.ErrorDetail("There is already a feature flag with this key.", code="unique")]}
            ) from exc
        raise exc

    @approval_gate(["feature_flag.enable", "feature_flag.update"])
    def create(self, validated_data: dict, *args: Any, **kwargs: Any) -> FeatureFlag:
        _pop_replication_request(validated_data)
        request = self.context["request"]
        validated_data["created_by"] = request.user
        validated_data["last_modified_by"] = request.user
        validated_data["team_id"] = self.context["team_id"]
        validated_data["version"] = 1  # This is the first version of the feature flag
        tags = validated_data.pop("tags", None)  # tags are created separately below as global tag relationships
        evaluation_contexts = validated_data.pop("evaluation_contexts", None)
        creation_context = validated_data.pop(
            "creation_context", "feature_flags"
        )  # default to "feature_flags" if an alternative value is not provided

        self._update_filters(validated_data)

        # Safety net: validate() already materialized this for gated creates, but keep it here for
        # any path that reaches create() without it (e.g. approved-CR re-apply builds a fresh payload).
        self._apply_remote_config_default_filters(validated_data, filters_key="filters")

        approved_payloads = self.context.get("approval_encrypted_payloads")
        if approved_payloads:
            apply_approved_encrypted_payloads(validated_data, approved_payloads)
        else:
            encrypt_flag_payloads(validated_data)

        analytics_dashboards = validated_data.pop("analytics_dashboards", None)

        try:
            with ImpersonatedContext(request), transaction.atomic():
                if not self._v2_write:
                    self._lock_flag_rows([], validated_data.get("filters"))
                    self._validate_dependency_runtimes(validated_data)
                if self._v2_write:
                    # Same lock as update(): a policy enabled after validate() must still deny the write.
                    lock_approval_policies(self._write_team.organization_id, shared=True)
                    self._reject_v2_approval_policy(self._write_team)
                # After the policy check, so a denied v2 create does not leave a tombstone renamed or removed.
                self._free_key_held_by_soft_deleted_flags(validated_data["key"])
                instance: FeatureFlag = super().create(validated_data)
                # In the same transaction as the flag, so a failed plan doesn't leave a flag that a retry can't
                # create again.
                self._apply_replication(instance)
        except IntegrityError as e:
            self._reraise_duplicate_key_violation(e)
        except OperationalError as e:
            self._reraise_deadlock(e)
            raise

        self._attempt_set_tags(tags, instance)
        self._attempt_set_evaluation_contexts(evaluation_contexts, instance)

        if analytics_dashboards is not None:
            for dashboard_id in analytics_dashboards:
                # nosemgrep: idor-lookup-without-team -- the analytics_dashboards field accepts only dashboard ids of this team
                FeatureFlagDashboards.objects.get_or_create(dashboard_id=dashboard_id, feature_flag=instance)

        analytics_metadata = instance.get_analytics_metadata()
        analytics_metadata["creation_context"] = creation_context
        report_user_action(
            request.user,
            "feature flag created",
            analytics_metadata,
            team=instance.team,
            request=request,
        )

        if isinstance(self.initial_data, dict) and "filters" in self.initial_data:
            _count_filters_write_success(self, "create", request)

        return instance

    def _register_launch_check(self, before: FlagDescription | None, flag: FeatureFlag, request: Any) -> None:
        try:
            if before and (after := describe_flag(flag)) and after != before:
                descriptions = {"before": asdict(before), "after": asdict(after)}
                team = flag.team

                def send_targeting_change() -> None:
                    source = {"source": get_event_source(request), "was_impersonated": is_impersonated(request)}
                    _send_launch_check(team, source | descriptions)

                transaction.on_commit(send_targeting_change, robust=True)
        except Exception as error:
            capture_exception(error)

    @approval_gate(list(FLAG_WRITE_APPROVAL_ACTIONS))
    def update(self, instance: FeatureFlag, validated_data: dict, *args: Any, **kwargs: Any) -> FeatureFlag:
        _pop_replication_request(validated_data)
        request = self.context["request"]
        request_data = self._request_body()

        # These are not flag fields, so they never reach the model. They come from the data this serializer validates,
        # not from the request body, because a service caller can pass a request whose body is for another endpoint.
        initial_data = getattr(self, "initial_data", None)
        rollback_input = FeatureFlagRollbackReasonSerializer(
            data=initial_data if isinstance(initial_data, dict) else {}
        )
        rollback_input.is_valid(raise_exception=True)
        rollback_change: ExposureChange | None = None
        launch_before: FlagDescription | None = None
        # The gate check can call the flags service. It runs before the row lock to keep that call out of the lock.
        # With the gate off, the contexts are never written, and the stale-write check does not compare them either.
        if "evaluation_contexts" in validated_data and not self._is_evaluation_contexts_feature_enabled():
            validated_data.pop("evaluation_contexts")

        if "deleted" in validated_data and validated_data["deleted"] is True:
            # Check for linked early access features
            if instance.features.exists():
                raise exceptions.ValidationError(
                    "Cannot delete a feature flag that is in use with early access features. Please delete the early access feature before deleting the flag."
                )

            # Check for linked running experiments. Draft, stopped, and completed
            # experiments may keep the flag so their historical results are preserved;
            # only a currently running experiment blocks deletion.
            running_experiments = [exp for exp in instance.experiment_set.filter(deleted=False) if exp.is_running]
            if running_experiments:
                experiment_names = ", ".join(f'"{exp.name}" (ID: {exp.id})' for exp in running_experiments)
                raise exceptions.ValidationError(
                    f"Cannot delete a feature flag that is linked to running experiment(s): {experiment_names}. Please stop the experiment(s) before deleting the flag."
                )

            # Asks the database rather than reading `is_used_in_replay_settings`. That field is
            # annotated on the list action alone, so a delete never sees it today, and querying
            # here keeps the guard reading live state if the annotation ever widens.
            if teams_gating_replay_on_flag(instance, key=instance.key).exists():
                raise exceptions.ValidationError(REPLAY_GATE_DELETE_ERROR)

        self._update_filters(validated_data)
        # The same checks run again on the locked rows, which is where they decide. This early run rejects a write
        # before the approval gate records a change request for it.
        self._recheck_lifecycle_dependencies(validated_data, instance)

        version = request_data.get("version", -1)
        runtime_checked = False

        try:
            with transaction.atomic():
                if self._v2_write:
                    lock_approval_policies(self._write_team.organization_id, shared=True)
                # select_for_update locks the database row so we ensure version updates are atomic.
                # Uses objects_including_soft_deleted so that restoring a soft-deleted flag
                # (setting deleted=False) can acquire the lock.
                # A runtime or status change also reads the dependencies stored on the flag, so lock those too.
                reads_stored_dependencies = any(
                    name in validated_data for name in ("evaluation_runtime", "active", "deleted", "archived")
                )
                documents = [] if self._v2_write else [validated_data.get("filters")]
                changes_definition = not self._v2_write and any(
                    name in validated_data for name in ("filters", "active", "deleted", "key")
                )
                locked_rows = self._lock_flag_rows(
                    [instance.pk],
                    *documents,
                    include_stored=reads_stored_dependencies and not self._v2_write,
                    with_dependents=changes_definition,
                )
                locked_instance = locked_rows.get(instance.pk)
                if locked_instance is None:
                    raise FeatureFlag.DoesNotExist
                locked_version = locked_instance.version or 0
                launch_before = None if self._v2_write else _describe_for_launch_check(locked_instance)
                replication_plan = getattr(self, "_replication_plan", None)
                if (
                    replication_plan is not None
                    and replication_plan.condition_ids is not None
                    and locked_version != (instance.version or 0)
                ):
                    # validate() matched the condition IDs to the conditions it read before the lock. A save since
                    # then can have changed those conditions, so the IDs could miss one or sit on the wrong one.
                    raise Conflict(flag_version_conflict_message(instance.version or 0, locked_version))

                # V1 cleanup must not strip unknown keys from a v2 document before validation.
                if not self._v2_write:
                    self._apply_stored_filter_rules(validated_data, locked_instance, request)

                # NOW check for conflicts after all transformations
                if self._v2_write:
                    self._reject_v2_approval_policy(self._write_team)
                    self._apply_v2_update(locked_instance, validated_data, locked_version)
                elif _is_stale_save(version, locked_instance.version):
                    if getattr(request, "strict_version_precondition", False):
                        # The default check below needs the caller's `original_flag` and only
                        # refuses a write whose own fields collide. A caller that sends a version
                        # and no prior state gets the strict reading: any change since that version
                        # refuses the write. The rollout actions rely on it, because a
                        # release-condition index only names the condition the caller read.
                        raise Conflict(flag_version_conflict_message(version, locked_version))
                    # Not a serializer field, so the client controls its type; the conflict helpers
                    # index into it by field name and would raise on a list or string.
                    original_flag = request_data.get("original_flag")
                    if not isinstance(original_flag, dict):
                        original_flag = {}
                    conflicting_changes = self._get_conflicting_changes(
                        locked_instance,
                        validated_data,
                        original_flag,
                    )
                    if len(conflicting_changes) > 0:
                        raise Conflict(flag_edit_conflict_message(locked_instance.last_modified_by, request.user))
                    validated_data = self._discard_unchanged_stale_fields(validated_data, original_flag)
                    if "filters" not in validated_data and "condition_ids" in validated_data:
                        # The condition IDs match the conditions this save sent, so they can't stay without them.
                        if locked_instance.condition_ids is None:
                            raise Conflict(flag_version_conflict_message(version, locked_version))
                        validated_data.pop("condition_ids")
                    self._validate_dependency_runtimes(validated_data, locked_instance)
                    runtime_checked = True

                # validate() checked the rows as loaded before the locks, or deferred the check for a stale version.
                # A concurrent write can change the locked rows, so check them again.
                if not runtime_checked:
                    self._validate_dependency_runtimes(validated_data, locked_instance)
                self._recheck_lifecycle_dependencies(validated_data, locked_instance)

                # Evaluation contexts are a reverse relation. The model update below cannot set them.
                evaluation_contexts = validated_data.pop("evaluation_contexts", None)

                if not self._v2_write:
                    # Runs after the version check, which drops the stale fields this write leaves unchanged.
                    self._recheck_cohort_references(locked_instance, validated_data)
                    rollback = rollback_input.validated_data
                    rollback_change = self._classify_for_rollback_reason(locked_instance, validated_data, rollback)
                    if rollback_change is not None:
                        locked_instance._activity_context = RollbackReasonContext(
                            rollback_reason=rollback["rollback_reason"],
                            rollback_reason_note=rollback.get("rollback_reason_note") or None,
                            exposure_direction=rollback_change.direction,
                        )

                # Continue with the update
                validated_data["version"] = locked_version + 1
                # The server sets these fields after the stale-write check. The check treats a value that differs
                # from `original_flag` as the client's change, so a server-set value there conflicts with every
                # change another writer made to the field.
                validated_data["last_modified_by"] = request.user
                # A stale save drops `deleted` when it matches `original_flag`. Reading it here keeps an echoed
                # `deleted: false` from restoring the key of a flag that another writer deleted.
                deleted = validated_data.get("deleted")
                # Deleting a flag that an experiment links renames its key, so a new flag can take the key.
                # Experiments reference the flag by foreign key, so the rename keeps them linked.
                if deleted is True and not locked_instance.deleted and locked_instance.experiment_set.exists():
                    validated_data["key"] = locked_instance.tombstoned_key()
                elif deleted is False and (restored_key := self._restored_key(locked_instance)) is not None:
                    validated_data["key"] = restored_key
                self._recheck_property_access_under_lock(instance, locked_instance, validated_data, evaluation_contexts)
                # Every read and the save below use the locked row, not the instance loaded
                # before the lock. `save()` writes every field, so applying this request to the
                # stale copy would restore whatever another writer changed in the meantime for
                # a field this request never sent. A soft delete from outside this serializer (the
                # file-system trash, or a bulk delete of a config version 1 flag) leaves `version`
                # untouched, so the version check above cannot catch it and the flag came back undeleted.
                old_key = locked_instance.key

                # Clear any soft-deleted tombstone on `new_key` so the (team, key)
                # unique constraint doesn't block the rename. Mirrors create().
                new_key = validated_data.get("key")
                if new_key and new_key != old_key and validated_data.get("deleted", locked_instance.deleted) is False:
                    self._free_key_held_by_soft_deleted_flags(new_key, exclude_pk=locked_instance.pk)

                _carry_loaded_state(instance, locked_instance)
                if (instance.version or 0) != locked_version:
                    # Another writer saved between the pre-lock read and the lock, so the relations that read loaded
                    # are old. A stale save does not write the relations it leaves unchanged. The response reads
                    # them again, because the next save sends back what this response returns, with the new version.
                    locked_instance.__dict__.pop("prefetched_tags", None)
                    locked_instance.__dict__.pop("_prefetched_objects_cache", None)

                with ImpersonatedContext(request):
                    # TaggedItemSerializerMixin.update writes the tags of initial_data. A stale save keeps unchanged
                    # tags in initial_data after the stale-write check drops them from validated_data. Writing them
                    # would revert the tags of another writer.
                    saved_instance = super(TaggedItemSerializerMixin, self).update(locked_instance, validated_data)
                    self._attempt_set_tags(validated_data.get("tags"), saved_instance)
                    # The stale-write check is only valid under this lock.
                    if evaluation_contexts is not None:
                        self._write_evaluation_contexts(evaluation_contexts, saved_instance)

                # The write landed on the locked row, which is a different object from the one
                # the caller handed us. A caller that keeps its own reference and re-serializes
                # it — the early access feature stage transitions do — would otherwise render
                # the values this write just replaced.
                _mirror_stored_fields(saved_instance, instance)
                instance = saved_instance
                # In the same transaction as the flag, so a failed plan doesn't leave new condition IDs without
                # the projects they replicate to.
                self._apply_replication(instance)
        except IntegrityError as e:
            self._reraise_duplicate_key_violation(e)
        except OperationalError as e:
            self._reraise_deadlock(e)
            raise

        # Continue with the update outside of the transaction. This is an intentional choice
        # to avoid deadlocks. Not to mention, before making the concurrency changes, these
        # updates were already occurring outside of a transaction.

        analytics_dashboards = validated_data.pop("analytics_dashboards", None)

        if analytics_dashboards is not None:
            for dashboard_id in analytics_dashboards:
                # nosemgrep: idor-lookup-without-team -- the analytics_dashboards field accepts only dashboard ids of this team
                FeatureFlagDashboards.objects.get_or_create(dashboard_id=dashboard_id, feature_flag=instance)

        # The linked feature flag is the source of truth for variants and aggregation group type;
        # experiment reads derive these from the flag (see ExperimentBaseSerializer).

        if old_key != instance.key:
            _update_feature_flag_dashboard(instance, old_key)
            # Enrollment lives in the v1 document; a v2 flag cannot back an early access feature.
            if detect_config_format(instance.filters).kind == "v1" and instance.has_feature_enrollment:
                from products.feature_flags.backend.tasks import migrate_feature_enrollment_on_key_change

                migrate_feature_enrollment_on_key_change.delay(instance.team_id, old_key, instance.id)

        report_user_action(
            request.user,
            "feature flag updated",
            instance.get_analytics_metadata(),
            team=instance.team,
            request=request,
        )
        if rollback_change is not None:
            report_user_action(
                request.user,
                "feature flag rollback reason given",
                {
                    "feature_flag_id": instance.id,
                    "feature_flag_version": instance.version,
                    "rollback_reason": rollback_input.validated_data["rollback_reason"],
                    "has_note": bool(rollback_input.validated_data.get("rollback_reason_note")),
                    "exposure_direction": rollback_change.direction,
                },
                team=instance.team,
                request=request,
            )
        self._register_launch_check(launch_before, instance, request)

        # If flag is using encrypted payloads, replace them with redacted string or unencrypted value
        # if the request was made with a personal API key
        if instance.has_encrypted_payloads:
            instance.filters["payloads"] = get_decrypted_flag_payloads_protected(
                request, instance.filters.get("payloads", {})
            )

        if isinstance(self.initial_data, dict) and "filters" in self.initial_data:
            _count_filters_write_success(self, "update", request)

        return instance

    def _classify_for_rollback_reason(
        self, locked_instance: FeatureFlag, validated_data: dict, rollback: dict
    ) -> ExposureChange | None:
        """Classifies the edit only when the request asks for a rollback reason or sends one, so other saves pay
        nothing. Returns the classification when the request sends a reason. Raises the `rollback_reason_required`
        409, and so refuses the save, when the request asks for a reason, sends none, and the edit lowers exposure."""
        reason = rollback.get("rollback_reason")
        if not rollback.get("ask_rollback_reason") and reason is None:
            return None

        stored_filters = self._normalized_stored_filters(locked_instance)
        change = classify_exposure_change(
            before=FlagExposureConfig(
                active=locked_instance.active,
                deleted=locked_instance.deleted,
                filters=stored_filters,
                key=locked_instance.key,
                bucketing_identifier=locked_instance.bucketing_identifier,
                ensure_experience_continuity=locked_instance.ensure_experience_continuity,
            ),
            after=FlagExposureConfig(
                active=validated_data.get("active", locked_instance.active),
                deleted=validated_data.get("deleted", locked_instance.deleted),
                filters=validated_data.get("filters", stored_filters),
                key=validated_data.get("key", locked_instance.key),
                bucketing_identifier=validated_data.get("bucketing_identifier", locked_instance.bucketing_identifier),
                ensure_experience_continuity=validated_data.get(
                    "ensure_experience_continuity", locked_instance.ensure_experience_continuity
                ),
            ),
        )
        if reason is None:
            if change.direction == ExposureDirection.LOWERS:
                raise Conflict(
                    detail="This edit lowers the flag's exposure. Send it again with a rollback_reason, or without "
                    "ask_rollback_reason to save it without one.",
                    code="rollback_reason_required",
                )
            return None
        return change

    @staticmethod
    def _normalized_stored_filters(locked_instance: FeatureFlag) -> dict:
        """The stored filters, normalized the way `validate_filters` normalizes the request's, so a shape the
        serializer rewrites (a condition without a `properties` key, an operator alias) does not read as an edit.
        Payloads are left out because the classifier does not read them and stored ones can be ciphertext."""
        stored = flag_filters.without_payloads(locked_instance.filters)
        structural = FeatureFlagFiltersSerializer(
            data=stored,
            context={FLAG_ID_CONTEXT_KEY: locked_instance.id, PRESERVE_UNKNOWN_KEYS_CONTEXT_KEY: True},
        )
        return structural.validated_data if structural.is_valid() else stored

    def _restored_key(self, flag: FeatureFlag) -> str | None:
        """The key to restore a soft-deleted flag with, or None when deleting it kept its key.

        Deleting a flag that an experiment links renames its key. Restoring it brings back the original key, or the
        original key with a numeric suffix when another flag has claimed it.
        """
        original_key = flag.key_without_tombstone()
        if original_key == flag.key:
            return None
        candidate = original_key
        counter = 2
        while (
            FeatureFlag.objects_including_soft_deleted.filter(
                key=candidate, team__project_id=self.context["project_id"]
            )
            .exclude(pk=flag.pk)
            .exists()
        ):
            candidate = f"{original_key}-{counter}"
            counter += 1
        return candidate

    def _discard_unchanged_stale_fields(self, validated_data: dict, original_flag: dict | None) -> dict:
        if not original_flag:
            return validated_data

        return {
            field: new_value
            for field, new_value in validated_data.items()
            if not _unchanged_from_original(field, new_value, original_flag)
        }

    def _get_conflicting_changes(
        self,
        current_instance: FeatureFlag,
        validated_data: dict,
        original_flag: dict | None,
    ) -> list[str]:
        """
        Returns the list of fields that have conflicts. A conflict is defined as a field that
        the current user is trying to change that has been changed by another user.

        If the field in validated_data is different from the original_flag, then the current user
        is trying to change it.

        If a field that the user is trying to change is different in the current_instance, then
        there is a conflict. A field without a stored value never conflicts.
        """

        if original_flag is None or original_flag == {}:
            return []

        conflicts = []
        for field, new_value in validated_data.items():
            if field not in original_flag or _unchanged_from_original(field, new_value, original_flag):
                continue
            stored = _stored_value_for_stale_check(current_instance, field)
            if stored is _NO_STORED_VALUE:
                continue
            stored = _stale_check_comparable(field, stored)
            # The original value differs from the stored one when another writer changed the field.
            original = _stale_check_comparable(field, original_flag[field])
            if original != stored and _stale_check_comparable(field, new_value) != stored:
                conflicts.append(field)
        return conflicts

    def _recheck_lifecycle_dependencies(self, validated_data: dict, instance: FeatureFlag) -> None:
        """Refuse a write that deletes or disables a flag that others depend on, or enables one with a disabled dependency.

        Called before the row locks and again under them. Only the second call is race-free, because it reads rows
        that no other writer can change until this transaction ends.
        """
        if validated_data.get("deleted") is True:
            raise_if_flag_has_dependents(instance, action="delete", visible=self._visible_flags)
        if validated_data.get("active") is False and instance.active:
            raise_if_flag_has_dependents(instance, visible=self._visible_flags)
        if validated_data.get("active") is True and not instance.active:
            filters = validated_data["filters"] if "filters" in validated_data else instance.filters
            disabled_dependencies = self._find_disabled_dependencies(filters)
            if disabled_dependencies:
                raise exceptions.ValidationError(
                    f"Cannot enable this feature flag because it depends on disabled flags: {_describe_flags(disabled_dependencies)}. "
                    f"Please enable the dependency flags first."
                )

    def _find_disabled_dependencies(self, filters: Mapping[str, JsonValue] | None) -> list[FeatureFlag]:
        """Find the disabled flags that the filters depend on and the caller can read.

        A disabled dependency the caller cannot read does not block the write, because the error would name it.
        """
        config = decode_config(filters)
        if isinstance(config, UnsupportedConfig):
            # validate() rejected every other unsupported format, so this is a v2 document parse_v2_config
            # cannot read. Under the row lock _apply_v2_update rejects it through config_writes.validate_stored,
            # or, when the request also sends filters, _resolve_v2_document validates the replacement.
            return []
        # A non-integer flag id raises in v1, as it always did; v2 skips it and leaves the 400 to the validator.
        invalid_ids: InvalidIds = "raise" if isinstance(config, ConfigV1) else "skip"
        dependency_ids = references(config, invalid_flag_ids=invalid_ids).flag_ids
        if not dependency_ids:
            return []

        # Find disabled dependency flags
        return list(
            self._readable_flags(
                FeatureFlag.objects.using(router.db_for_write(FeatureFlag)).filter(
                    team__project_id=self.context["project_id"],
                    id__in=dependency_ids,
                    active=False,
                )
            ).order_by("key")
        )

    def _apply_stored_filter_rules(self, validated_data: dict, instance: FeatureFlag, request: Any) -> None:
        """Resolve the parts of this write that are decided by what the flag already stores.

        Both rules below can seed ``validated_data["filters"]`` from the stored value on a
        request that sent none, and the save writes that value back in full. Reading a copy
        loaded before the row lock would therefore restore whatever another writer changed in
        between, on a request that never mentioned targeting.
        """
        # Resolve `has_encrypted_payloads` against the instance so a partial PATCH
        # that omits the boolean still routes through the right path.
        effective_has_encrypted = validated_data.get("has_encrypted_payloads", instance.has_encrypted_payloads)

        if effective_has_encrypted:
            # Ensure downstream helpers (e.g. encrypt_flag_payloads) see the
            # flag even when the client didn't echo it back in this PATCH.
            validated_data["has_encrypted_payloads"] = True
            filters = validated_data.get("filters")
            new_true_payload = ((filters or {}).get("payloads") or {}).get("true")
            approved_payloads = self.context.get("approval_encrypted_payloads")

            if approved_payloads:
                # The approved change request holds its payload as ciphertext, separate from the
                # change being replayed, which carries only the sentinel. Restore the stored
                # ciphertext for the keys the approval does not carry, then swap the approved
                # ciphertext in over the keys it does.
                if filters is not None:
                    stored_payloads = (instance.filters or {}).get("payloads") or {}
                    filters["payloads"] = restore_redacted_flag_payloads(filters.get("payloads") or {}, stored_payloads)
                apply_approved_encrypted_payloads(validated_data, approved_payloads)
            elif not new_true_payload or new_true_payload == REDACTED_PAYLOAD_VALUE:
                # Preserve the existing encrypted payload when the request didn't
                # supply a fresh one — either because `filters.payloads` was
                # omitted (partial PATCH from the V2 form), the redacted
                # placeholder was echoed back, or an empty string slipped past
                # `validate_filters` (defense in depth: the public API rejects
                # `""` as invalid JSON upstream, but direct serializer callers
                # could still land here). Only re-inject when `filters` is
                # being sent, so a filters-less PATCH stays a partial update.
                if filters is not None:
                    stored_payloads = (instance.filters or {}).get("payloads") or {}
                    if not stored_payloads.get("true"):
                        raise exceptions.ValidationError(
                            "An encrypted payload is required when has_encrypted_payloads is true."
                        )
                    payloads = restore_redacted_flag_payloads(filters.get("payloads") or {}, stored_payloads)
                    payloads["true"] = stored_payloads["true"]
                    filters["payloads"] = payloads
            else:
                encrypt_flag_payloads(validated_data)

        elif instance.has_encrypted_payloads:
            # Downgrading from encrypted to non-encrypted. Strip leftover
            # ciphertext so a partial PATCH that only flipped the bit doesn't
            # leave the prior encrypted blob exposed as a normal payload on
            # subsequent reads (redaction is gated on has_encrypted_payloads).
            filters = validated_data.get("filters")
            if filters is None:
                # Client didn't send filters; inject a copy of instance.filters
                # with the encrypted "true" payload removed.
                new_filters = copy.deepcopy(instance.filters or {})
                payloads = new_filters.get("payloads") or {}
                payloads.pop("true", None)
                new_filters["payloads"] = payloads
                validated_data["filters"] = new_filters
            else:
                # Client sent filters. Drop every empty/missing/redacted echo; a fresh
                # non-empty plaintext is left alone (the user explicitly set a new payload
                # during the downgrade). Keeping a redacted key would write the placeholder
                # over ciphertext that is unreadable once the flag is unencrypted.
                payloads = filters.get("payloads") or {}
                filters["payloads"] = {k: v for k, v in payloads.items() if v and v != REDACTED_PAYLOAD_VALUE}

        # Opportunistically strip legacy keys on save, including on a write that sent no filters.
        # A caller that declares the exemption is spared: it would otherwise persist a rewritten
        # filters object for a change that never mentioned targeting.
        if not getattr(request, "skip_opportunistic_filter_cleanup", False):
            previous_filters = validated_data.get("filters") or instance.filters
            if previous_filters and LEGACY_UNKNOWN_FILTER_KEYS & previous_filters.keys():
                validated_data["filters"] = {
                    k: v for k, v in previous_filters.items() if k not in LEGACY_UNKNOWN_FILTER_KEYS
                }

    def _update_filters(self, validated_data):
        if "get_filters" in validated_data:
            validated_data["filters"] = validated_data.pop("get_filters")

    def get_status(self, feature_flag: FeatureFlag) -> str:
        checker = FeatureFlagStatusChecker(feature_flag=feature_flag)
        flag_status, _ = checker.get_status()
        return flag_status.name

    def _annotate_condition_cohorts(self, instance: FeatureFlag, filters: dict[str, Any]) -> None:
        # A document in another config version can still hold `groups`. Annotating it would mark its live
        # cohorts as deleted.
        if detect_config_format(filters).kind != "v1":
            return
        cohort_props = list(_cohort_properties((filters or {}).get("groups")))
        if not cohort_props:
            return

        # FeatureFlagListSerializer loads the cohorts of a whole page. Retrieve and writes serialize one flag.
        cohorts = self.context.get(CONDITION_COHORTS_CONTEXT_KEY)
        if cohorts is None:
            cohorts = _load_condition_cohorts([instance], self.context["project_id"])

        for cohort_prop in cohort_props:
            cohort_id = _condition_cohort_id(cohort_prop.get("value"))
            cohort = cohorts.get(cohort_id) if cohort_id is not None else None
            cohort_prop["cohort_name"] = cohort.name if cohort else None
            # The flag evaluator loads only non-deleted cohorts. A condition on a deleted or missing
            # cohort fails the flag. A client that echoes these keys back can store them. Removing a
            # key here hides that stale value on a live cohort.
            markers = {"cohort_deleted": cohort is None or cohort.deleted, "cohort_missing": cohort is None}
            for key in _COHORT_MARKER_KEYS:
                if markers[key]:
                    cohort_prop[key] = True
                else:
                    cohort_prop.pop(key, None)

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        filters = representation.get("filters", {})

        self._annotate_condition_cohorts(instance, filters)

        # Resolve group key display names for $group_key filters. Check both
        # the flag-level and per-condition-set aggregation_group_type_index to
        # find the relevant group type indices.
        group_key_props = self._get_group_key_properties_from_filters(filters)
        if group_key_props:
            group_type_indices: set[int] = set()
            flag_level_index = filters.get("aggregation_group_type_index")
            if flag_level_index is not None:
                group_type_indices.add(flag_level_index)
            for condition_group in filters.get("groups", []):
                condition_index = condition_group.get("aggregation_group_type_index")
                if condition_index is not None:
                    group_type_indices.add(condition_index)

            if group_type_indices:
                group_keys: set[str] = set()
                for prop in group_key_props:
                    prop_value = prop.get("value")
                    if isinstance(prop_value, list):
                        group_keys.update(str(v) for v in prop_value)
                    elif prop_value is not None:
                        group_keys.add(str(prop_value))

                if group_keys:
                    from posthog.models.group.util import get_groups_by_type_indices

                    group_names: dict[str, str] = {}
                    for group in get_groups_by_type_indices(instance.team_id, group_type_indices, group_keys):
                        name = group.group_properties.get("name")
                        group_names[group.group_key] = str(name) if name else group.group_key

                    for prop in group_key_props:
                        prop["group_key_names"] = group_names

        representation["filters"] = filters
        return representation

    def get_experiment_set(self, obj: FeatureFlag) -> list[int]:
        return [exp.id for exp in _live_experiments(obj)]

    @extend_schema_field(FeatureFlagExperimentSetMetadataSerializer(many=True))
    def get_experiment_set_metadata(self, obj: FeatureFlag) -> list[dict]:
        # `is_running` mirrors the deletion guard: only a running experiment blocks flag deletion
        return [
            {
                "id": exp.id,
                "name": exp.name,
                "is_running": exp.is_running,
                "feature_flag_rule_id": exp.feature_flag_rule_id,
            }
            for exp in _live_experiments(obj)
        ]


# Migration 0546 backfilled `creation_mode="template"` onto dashboards matching these, so together
# they identify a generated usage dashboard even after its flag is gone.
USAGE_DASHBOARD_NAME_PREFIX = "Generated Dashboard: "
USAGE_DASHBOARD_DESCRIPTION_PREFIX = "This dashboard was generated by the feature flag with key ("


def reject_unreadable_scheduled_change(flag: FeatureFlag, payload: Any, user: User) -> None:
    """Refuse a scheduled change to ``flag`` whose release conditions use a property ``user`` cannot read,
    or that adds a reference to a cohort ``user`` cannot view.

    Call it when the member saves the change. The schedule applies as saved when it fires, without checking again.
    It accepts a payload too malformed to apply, and the applier refuses that payload when it fires.
    """
    if not isinstance(payload, dict):
        return
    try:
        serializer_data = build_scheduled_change_serializer_data(flag, payload)
    except (TypeError, ValueError):
        return
    if serializer_data is None:
        return
    FeatureFlagSerializer(
        flag,
        context={
            "request": ServiceRequest(user, method="PATCH"),
            "team_id": flag.team_id,
            "project_id": flag.team.project_id,
        },
    ).reject_unreadable_schedule(serializer_data)


def _update_feature_flag_dashboard(feature_flag: FeatureFlag, old_key: str) -> None:
    if not old_key:
        return

    update_feature_flag_dashboard(feature_flag, old_key)


class GroupsJSONField(serializers.CharField):
    """
    CharField that parses JSON object strings.
    Matches legacy behavior of json.loads(request.GET.get("groups", "{}")).
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("default", "{}")
        kwargs.setdefault("allow_blank", True)
        kwargs.setdefault("help_text", "Groups for feature flag evaluation (JSON object string)")
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        # Handle case where data is already a dict (from previous parsing or direct assignment)
        if isinstance(data, dict):
            return data

        value = super().to_internal_value(data)
        if not value:
            return {}
        try:
            parsed = json.loads(value)
            if not isinstance(parsed, dict):
                raise serializers.ValidationError("groups must be a JSON object")
            return parsed
        except (json.JSONDecodeError, ValueError):
            raise serializers.ValidationError("Invalid JSON in groups parameter")


class FlagKeysField(serializers.ListField):
    """
    ListField that also accepts a single JSON-array string.

    MCP clients JSON-stringify array query params into one value (e.g. `flag_keys=["a","b"]`),
    while browsers/curl send repeated params (`flag_keys=a&flag_keys=b`). Support both.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("child", serializers.CharField())
        kwargs.setdefault("required", False)
        kwargs.setdefault("allow_empty", True)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        if isinstance(data, list) and len(data) == 1 and isinstance(data[0], str):
            candidate = data[0].strip()
            if candidate.startswith("["):
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    raise serializers.ValidationError("Invalid JSON in flag_keys parameter")
                if not isinstance(parsed, list):
                    raise serializers.ValidationError("flag_keys must be a JSON array")
                data = parsed

        return super().to_internal_value(data)


class MyFlagsQuerySerializer(serializers.Serializer):
    groups = GroupsJSONField()
    flag_keys = FlagKeysField(
        help_text=(
            "Optional list of flag keys to scope the response to. When omitted, every flag in the project is "
            "returned with its evaluated value, which can be a very large payload on projects with many flags. "
            "Pass the specific flag(s) you want to check to keep the response small. Accepts either repeated "
            'query params (flag_keys=a&flag_keys=b) or a JSON array string (flag_keys=["a","b"]).'
        ),
    )


class EvaluationReasonsQuerySerializer(serializers.Serializer):
    distinct_id = serializers.CharField(required=True, help_text="User distinct ID")
    groups = GroupsJSONField()
    flag_keys = FlagKeysField(
        help_text=(
            "Optional list of flag keys to scope the response to. When omitted, evaluation reasons are "
            "returned for every flag in the project, which can be a very large payload on projects with "
            "many flags. Pass the specific flag(s) you are debugging to keep the response small. Accepts "
            "either repeated query params (flag_keys=a&flag_keys=b) or a JSON array string "
            '(flag_keys=["a","b"]).'
        ),
    )


class ActivityQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(required=False, default=10, min_value=1, help_text="Number of items per page")
    page = serializers.IntegerField(required=False, default=1, min_value=1, help_text="Page number")


class EvaluationReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(help_text="The reason for the evaluation result")
    condition_index = serializers.IntegerField(
        allow_null=True,
        help_text="The index of the condition that matched, if applicable",
    )
    description = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Human-readable explanation of the evaluation result. Carries the extra signal when the "
            "reason code is coarse, for example a non-match decided by a behavioral or real-time cohort "
            "whose membership is not fully evaluated here, which can disagree with the cohort's member list."
        ),
    )


class FlagEvaluationResultSerializer(serializers.Serializer):
    value = serializers.JSONField(help_text="The evaluated value of the feature flag (boolean or variant key string)")
    evaluation = EvaluationReasonSerializer()


class EvaluationReasonsResponseSerializer(serializers.Serializer):
    """
    Response for evaluation_reasons endpoint.

    Structure: Dict[flag_key: str, FlagEvaluationResultSerializer]
    See OpenApiExample for concrete shape.
    """

    pass


class WholeNumberFloatField(serializers.FloatField):
    """Keeps a fractional rollout, and leaves a whole one as the integer the API already sent.

    A plain FloatField renders 40 as 40.0, which moves the documented type of a published
    response from integer to number. FinitePercentageField normalizes the same data on the
    write side for the same reason.
    """

    # DRF stubs type the base `Field.to_representation` as `-> str`, so a numeric return trips
    # `[override]`. FloatField itself returns a float at runtime, so the narrower type is correct.
    def to_representation(self, value: Any) -> int | float:  # type: ignore[override]
        number = float(value)
        return int(number) if number.is_integer() else number


class FeatureFlagRolloutSummarySerializer(serializers.Serializer):
    effectively_full_rollout = serializers.BooleanField(
        help_text=(
            "True if the flag is effectively rolled out to everyone, independent of recent evaluation. "
            "For boolean flags this means at least one release condition targets 100% with no property "
            "filters, or there are no release conditions. For multivariate flags it means every release "
            "condition a user can reach, up to the first one at 100% with no property filters, serves the "
            "same variant. In a flag of either type that mixes person and group aggregation, only a "
            "person-level condition counts as that 100% condition. This is the signal for "
            "'fully rolled out' / GA, unlike `status`, "
            "which only reflects recent evaluation."
        )
    )
    has_targeting_conditions = serializers.BooleanField(
        help_text=(
            "True if any release condition has property filters, i.e. the flag is conditionally targeted "
            "rather than a blanket rollout. This says nothing about which condition produced "
            "`max_rollout_percentage`: the two fields are computed independently over the whole condition "
            "list."
        )
    )
    max_rollout_percentage = WholeNumberFloatField(
        allow_null=True,
        help_text=(
            "Highest rollout percentage (0-100) across the flag's release conditions, treating a missing "
            "percentage as 100. Null when the flag has no release conditions. The maximum can come from an "
            "untargeted condition even when `has_targeting_conditions` is true, so it cannot be attributed "
            "to a targeted condition or read as a share of a targeted segment."
        ),
    )
    is_multivariate = serializers.BooleanField(
        help_text="True if the flag serves multiple variants (has a multivariate variant set)."
    )


class FeatureFlagStatusResponseSerializer(serializers.Serializer):
    status = serializers.CharField(
        help_text=(
            "Staleness classification: active, stale, archived, deleted, or unknown. This is not the serving "
            "state, and this response carries no serving-state field: read the `active` field of the flag "
            "itself from the list or retrieve endpoint. A disabled flag that is not archived or deleted "
            "reports 'active', because disabled flags are not evaluated for staleness. 'active' also does "
            "NOT mean the flag is fully rolled out. Use the `rollout` object to determine rollout completeness."
        )
    )
    reason = serializers.CharField(help_text="Human-readable explanation of the status")
    reason_states_rollout = serializers.BooleanField(
        help_text=(
            "True when `reason` already describes the flag's rollout, which happens when the status was reached "
            "from the configuration rather than from evaluation data. A caller that narrates the rollout "
            "separately should stay quiet rather than repeat it."
        )
    )
    rollout = FeatureFlagRolloutSummarySerializer(
        help_text="Summary of the flag's rollout configuration, for determining whether it is fully rolled out."
    )


class DependentFlagSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Feature flag ID")
    key = serializers.CharField(help_text="Feature flag key")
    name = serializers.CharField(help_text="Feature flag name")


class FeatureFlagTestEvaluationRequestSerializer(serializers.Serializer):
    distinct_id = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text="User distinct ID to test against (mutually exclusive with person_id)",
    )
    person_id = serializers.CharField(
        required=False, allow_blank=False, help_text="Person ID to test against (mutually exclusive with distinct_id)"
    )
    timestamp = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional point-in-time to evaluate the flag against — both flag conditions "
            "and person properties are reconstructed as they existed at that timestamp. "
            "ISO 8601 with timezone, e.g. ``2026-04-29T15:30:00Z`` or ``2026-04-29T15:30:00+00:00``. "
            "Naive timestamps (no timezone) are interpreted as UTC."
        ),
    )
    groups = serializers.JSONField(
        required=False,
        default=dict,
        help_text="Groups for feature flag evaluation (JSON object, defaults to empty dict)",
    )

    def validate_groups(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise serializers.ValidationError("groups must be a JSON object")
        return value

    def validate(self, attrs):
        distinct_id = attrs.get("distinct_id")
        person_id = attrs.get("person_id")

        if not distinct_id and not person_id:
            raise serializers.ValidationError("Either distinct_id or person_id must be provided")

        if distinct_id and person_id:
            raise serializers.ValidationError("Cannot provide both distinct_id and person_id")

        return attrs


class FeatureFlagConditionPropertyAnalysisSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Property key")
    operator = serializers.CharField(help_text="Comparison operator")
    value = serializers.JSONField(
        allow_null=True,
        help_text="Expected property value. Null for operators that take no value, such as `is_set` and `is_not_set`.",
    )
    type = serializers.CharField(help_text="Property type (person, group, etc.)")
    actual_value = serializers.JSONField(
        allow_null=True,
        help_text=(
            "Actual property value from user. Null when the property is not set, "
            "or when property access control hides it from the requesting user."
        ),
    )
    matched = serializers.BooleanField(help_text="Whether this property condition matched")
    explanation = serializers.CharField(help_text="Human-readable explanation of the match result")


class FeatureFlagConditionAnalysisSerializer(serializers.Serializer):
    index = serializers.IntegerField(help_text="Index of this condition in the feature flag")
    matched = serializers.BooleanField(
        help_text=(
            "True when this condition was the one that determined the flag's outcome. "
            "Use this to find the winning condition — at most one condition per flag is True."
        )
    )
    properties_matched = serializers.BooleanField(
        required=False,
        help_text=(
            "True when every property in this condition evaluated to true, regardless of "
            "whether this condition was the eventual winner."
        ),
    )
    explanation = serializers.CharField(
        help_text="Human-readable explanation of why this condition matched/didn't match"
    )
    rollout_percentage = serializers.FloatField(help_text="Rollout percentage for this condition (0.0-100.0)")
    rollout_excluded = serializers.BooleanField(
        help_text="Whether this condition matched properties but was excluded due to rollout"
    )
    variant = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="Variant associated with this condition. Empty or null when the condition has no variant override.",
    )
    properties = FeatureFlagConditionPropertyAnalysisSerializer(
        many=True, help_text="Analysis of each property in this condition"
    )


class FeatureFlagTestEvaluationResponseSerializer(serializers.Serializer):
    flag_key = serializers.CharField(help_text="Feature flag key")
    result = serializers.JSONField(help_text="The evaluated value of the feature flag (boolean or variant key string)")
    reason = serializers.CharField(help_text="The reason for the evaluation result")
    reason_description = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Human-readable explanation of the evaluation result. Set when the reason code is coarse, "
            "for example a non-match decided by a behavioral or real-time cohort whose membership is not "
            "fully evaluated here, which can disagree with the cohort's member list."
        ),
    )
    condition_index = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "The index of the condition that matched, if applicable. For a flag with config version 2, the "
            "zero-based index of the rule in `filters.rules` that decided the result, or null when no rule decided it."
        ),
    )
    payload = serializers.JSONField(allow_null=True, help_text="Payload associated with the flag result, if any")
    person_properties = serializers.DictField(
        help_text=(
            "Person properties at the time of evaluation (for historical evaluations). "
            "Properties that property access control hides from the requesting user are omitted."
        )
    )
    evaluation_distinct_id = serializers.CharField(
        allow_null=True,
        help_text=(
            "The distinct_id used for rollout/variant bucketing. Echoes the caller-provided "
            "distinct_id when one was sent; null on the person_id path so the endpoint doesn't "
            "leak the person's other distinct_ids to a feature_flag:read-only token."
        ),
    )
    conditions = FeatureFlagConditionAnalysisSerializer(
        many=True,
        help_text=(
            "Detailed analysis of each condition in the feature flag. Always empty for a flag with config "
            "version 2, which `conditions_unavailable_reason` then explains."
        ),
    )
    conditions_unavailable_reason = serializers.CharField(
        required=False,
        help_text=(
            "Present only when `conditions` is empty because the evaluated config has no per-condition "
            "analysis. An empty list then does not mean the flag has no conditions or rules."
        ),
    )


class FeatureFlagVersionResponseSerializer(serializers.ModelSerializer):
    """Feature flag state at a given version plus reconstruction metadata."""

    created_by = serializers.IntegerField(read_only=True, allow_null=True)
    filters = serializers.DictField(read_only=True)
    is_historical = serializers.BooleanField(
        read_only=True,
        help_text="False for the current version; true for reconstructed historical versions.",
    )
    version_timestamp = serializers.DateTimeField(read_only=True, allow_null=True)
    modified_by = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="User from the activity log entry that produced this version.",
    )

    class Meta:
        model = FeatureFlag
        fields = [
            "id",
            "key",
            "name",
            "filters",
            "active",
            "deleted",
            "archived",
            "version",
            "ensure_experience_continuity",
            "has_enriched_analytics",
            "is_remote_configuration",
            "has_encrypted_payloads",
            "evaluation_runtime",
            "bucketing_identifier",
            "last_called_at",
            "created_at",
            "created_by",
            "is_historical",
            "version_timestamp",
            "modified_by",
        ]


class UserBlastRadiusRequestSerializer(serializers.Serializer):
    condition = serializers.DictField(required=True, help_text="The release condition to evaluate")
    group_type_index = serializers.IntegerField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Group type index for group-based flags (null for person-based flags)",
    )


class UserBlastRadiusResponseSerializer(serializers.Serializer):
    affected = serializers.IntegerField(
        help_text="Number of entities matching the condition (users or groups depending on group_type_index)"
    )
    total = serializers.IntegerField(help_text="Total number of entities of this type in the project")


# HYPERCACHE CONTRACT: This serializer defines the JSON schema that the Rust feature-flags
# service deserializes. Field changes (renames, removals, type changes) must follow the
# expand-and-contract pattern. Run the contract tests to verify compatibility:
#   pytest products/feature_flags/backend/test/test_flags_cache.py -k "test_serializer_output_matches_fixture_schema"
# See also: rust/feature-flags/src/flags/flag_models.rs (FeatureFlag struct)
class MinimalFeatureFlagSerializer(serializers.ModelSerializer):
    filters = serializers.DictField(source="get_filters", required=False)
    evaluation_contexts = serializers.SerializerMethodField()

    class Meta:
        model = FeatureFlag
        fields = [
            "id",
            "team_id",
            "name",
            "key",
            "filters",
            "deleted",
            "active",
            "ensure_experience_continuity",
            "version",
            "evaluation_runtime",
            "bucketing_identifier",
            "evaluation_contexts",
        ]

    def get_evaluation_contexts(self, feature_flag: FeatureFlag) -> list[str]:
        try:
            cached = getattr(feature_flag, "_evaluation_tag_names", None)
            if cached is not None:
                return cached or []

            if (
                hasattr(feature_flag, "_prefetched_objects_cache")
                and "flag_evaluation_contexts" in feature_flag._prefetched_objects_cache
            ):
                return [ec.evaluation_context.name for ec in feature_flag.flag_evaluation_contexts.all()]

            from products.feature_flags.backend.models.evaluation_context import FeatureFlagEvaluationContext

            return list(
                FeatureFlagEvaluationContext.objects.filter(feature_flag=feature_flag)
                .select_related("evaluation_context")
                .values_list("evaluation_context__name", flat=True)
            )
        except Exception:
            return []


class EvaluationFeatureFlagSerializer(MinimalFeatureFlagSerializer):
    """Flag representation for the SDK-facing evaluation paths: the flags cache the Rust
    service reads (`serialize_feature_flags`) and the local-evaluation response.

    Adds `has_experiment` on top of the minimal flag shape. It lives here rather than on
    MinimalFeatureFlagSerializer so the many UI endpoints that embed the minimal serializer
    (surveys, early access features, product tours, experiments, my_flags) don't each pay a
    per-flag experiment lookup for a field only the SDKs consume.
    """

    has_experiment = serializers.SerializerMethodField(
        help_text=(
            "True if the flag has at least one non-deleted linked experiment. SDKs use this to decide whether "
            "to keep all $feature_flag_called event properties or send a minimal event."
        )
    )

    class Meta(MinimalFeatureFlagSerializer.Meta):
        fields = [*MinimalFeatureFlagSerializer.Meta.fields, "has_experiment"]

    def get_has_experiment(self, feature_flag: FeatureFlag) -> bool:
        # The evaluation/cache batch queries set `_has_experiment` from one bulk read,
        # so this avoids an N+1. The exists() fallback only fires for unannotated callers.
        cached = getattr(feature_flag, "_has_experiment", None)
        if cached is not None:
            return cached
        # The experiments facade imports this module, so a module-level import would be circular.
        from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415

        return experiments_api.flag_has_live_experiment(feature_flag.pk)


class MyFlagsResponseSerializer(serializers.Serializer):
    feature_flag = MinimalFeatureFlagSerializer()
    value = serializers.JSONField()


class MyFlagsResponseListSerializer(serializers.ListSerializer):
    child = MyFlagsResponseSerializer()


class BulkKeysRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        allow_empty=True,
        help_text=(
            "Feature flag IDs to look up keys for. Strings of digits are also accepted; any other value "
            "is reported in the response `warning` field and otherwise ignored."
        ),
    )


class BulkKeysResponseSerializer(serializers.Serializer):
    keys = serializers.DictField(
        child=serializers.CharField(),
        help_text="Mapping of feature flag ID (as a string) to flag key, for IDs that exist in this project.",
    )
    warning = serializers.CharField(
        required=False,
        help_text="Present when some submitted IDs were not numeric and were ignored.",
    )


class BulkDeleteFiltersSerializer(serializers.Serializer):
    """Allowed filter keys for bulk_delete — same shape as the list endpoint's query params."""

    active = serializers.ChoiceField(
        choices=["true", "false", "STALE"],
        required=False,
        help_text=STALE_ACTIVE_PARAM_DESCRIPTION,
    )
    created_by_id = serializers.IntegerField(
        required=False,
        help_text="Filter to flags created by a specific user ID.",
    )
    search = serializers.CharField(
        required=False,
        help_text=(
            "Search by feature flag key or name (case-insensitive). "
            "Spaces, underscores, and hyphens count as the same separator. "
            "The words of the term must appear together and in order, so a shorter term matches more flags."
        ),
    )
    type = serializers.ChoiceField(
        choices=["boolean", "multivariant", "experiment", "remote_config"],
        required=False,
        help_text="Filter by flag type.",
    )
    evaluation_runtime = serializers.ChoiceField(
        choices=FeatureFlag.EVALUATION_RUNTIME_CHOICES,
        required=False,
        help_text="Filter by evaluation runtime.",
    )
    excluded_properties = serializers.CharField(
        required=False,
        help_text="JSON-encoded property filter to exclude. Same shape as the list endpoint.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Tag names to filter by. Flags carrying at least one of these tags match.",
    )
    excluded_tags = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Tag names to exclude. Flags carrying any of these tags are filtered out.",
    )
    has_evaluation_contexts = serializers.BooleanField(
        required=False,
        help_text="When true, only matches flags with at least one evaluation context.",
    )
    archived = serializers.BooleanField(
        required=False,
        help_text="Filter by archived state. When omitted, archived flags are excluded.",
    )


class BulkDeleteRequestSerializer(serializers.Serializer):
    filters = BulkDeleteFiltersSerializer(
        required=False,
        help_text=(
            "Filter criteria — same shape as the list endpoint's query params. Mutually exclusive with `ids`. "
            "Use this to bulk-delete by search/active/tags/etc. instead of supplying explicit IDs."
        ),
    )
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        help_text="Explicit feature flag IDs to soft-delete. Mutually exclusive with `filters`.",
    )


class BulkDeleteDeletedItemSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID of the soft-deleted flag.")
    key = serializers.CharField(help_text="The flag key at the time of deletion.")
    rollout_state = serializers.ChoiceField(
        choices=["fully_rolled_out", "not_rolled_out", "partial"],
        help_text="Rollout state captured before deletion.",
    )
    active_variant = serializers.CharField(
        allow_null=True,
        help_text="Variant key when a multivariate flag was fully rolled out to a single variant; otherwise null.",
    )


class BulkDeleteErrorItemSerializer(serializers.Serializer):
    id = serializers.JSONField(
        help_text="Feature flag ID — integer for valid inputs; the original raw value for invalid inputs."
    )
    key = serializers.CharField(required=False, help_text="The flag key, when known.")
    reason = serializers.CharField(help_text="Human-readable reason the flag could not be deleted.")


class BulkDeleteResponseSerializer(serializers.Serializer):
    """
    Schema-only — referenced from ``@extend_schema(responses=...)`` to describe the wire format.
    Never instantiate this for validation or call ``.is_valid()`` / ``.errors`` on it: the
    declared ``errors`` field shadows DRF's inherited ``Serializer.errors`` ReturnDict property,
    so accessing ``serializer.errors`` would return this field descriptor instead of validation
    errors. The handler builds the response dict directly; this class exists only so drf-spectacular
    can render the response in the OpenAPI spec and downstream generated clients.
    """

    deleted = BulkDeleteDeletedItemSerializer(many=True, help_text="Flags successfully soft-deleted.")
    # Explicit ListSerializer avoids the many=True descriptor magic that confuses type checkers.
    errors: serializers.ListSerializer = serializers.ListSerializer(  # type: ignore[assignment]
        child=BulkDeleteErrorItemSerializer(),
        help_text="Flags that could not be deleted, with reasons.",
    )


def flag_lifecycle_responses(
    bad_request: str | None = None, *, approval_gated: bool = True, version_precondition: bool = False
) -> dict[int, Any]:
    """Response schemas for a flag lifecycle action.

    ``bad_request`` is the 400 that action can actually produce, on top of the soft-deleted
    refusal every one of them makes. Documenting the union of all of them would tell an agent
    to expect failures its action cannot raise.

    ``approval_gated`` says the same thing about the 409. The gate on
    ``FeatureFlagSerializer.update`` only carries the enable, disable and update actions, and
    every one of them declines a change that sets neither ``active`` nor ``filters``. An
    action whose write is ``archived`` alone therefore never opens a change request.

    ``version_precondition`` adds the other reason an action returns 409. OpenAPI carries one
    description per status code, so an action that can produce both has to describe both here.
    """
    responses: dict[int, Any] = {200: FeatureFlagSerializer}
    conflicts = []
    if version_precondition:
        conflicts.append(
            "The flag changed after the version you sent. Nothing was written. Read the flag again and "
            "decide the change against its current definition."
        )
    if approval_gated:
        conflicts.append(
            "An approval policy gates this change. A change request was opened, or an open one was returned "
            "if the same action was already pending; the flag is unchanged."
        )
    if conflicts:
        # The two 409 reasons render different bodies, so the schema names both rather than
        # picking one and describing the other in prose.
        conflict_response: Any = FlagActionErrorSerializer
        if version_precondition and approval_gated:
            conflict_response = PolymorphicProxySerializer(
                component_name="FeatureFlagActionConflict",
                serializers=[FlagActionErrorSerializer, FlagApprovalConflictSerializer],
                resource_type_field_name=None,
            )
        elif approval_gated:
            conflict_response = FlagApprovalConflictSerializer
        responses[409] = OpenApiResponse(response=conflict_response, description=" ".join(conflicts))
    # Every action built on this refuses a soft-deleted flag, and that refusal is built as a
    # plain response rather than raised, so it renders a different body from the exception
    # envelope the other 400s use. The schema names both rather than picking one.
    reasons = ["The flag is deleted."]
    bad_request_bodies: list[Any] = [FlagActionErrorSerializer, FlagDeletedRejectionSerializer]
    if approval_gated:
        # A change matching several policies cannot be gated by one change request, so the gate
        # refuses it with a third body.
        reasons.append("The change matches more than one approval policy.")
        bad_request_bodies.append(FlagPolicyConflictSerializer)
    if bad_request is not None:
        reasons.append(bad_request)
    responses[400] = OpenApiResponse(
        response=PolymorphicProxySerializer(
            component_name="FeatureFlagActionBadRequest",
            serializers=bad_request_bodies,
            resource_type_field_name=None,
        ),
        description=" ".join(reasons),
    )
    return responses


class FlagActionErrorSerializer(serializers.Serializer):
    """The body every DRF exception on these actions renders as.

    `ErrorResponseSerializer` declares a single `error` key, which no response on this viewset
    produces: the project exception handler renders this envelope instead. Declaring the wrong
    shape reaches the generated clients and the MCP tools, where an agent reads a key that is
    never there.
    """

    type = serializers.CharField(help_text="Error class, for example `validation_error`.")
    code = serializers.CharField(help_text="Machine-readable reason, for example `invalid_input`.")
    detail = serializers.CharField(help_text="Human-readable description of what was refused.")
    attr = serializers.CharField(
        allow_null=True, help_text="Request field the error belongs to, or null when it belongs to no single field."
    )


class FlagDeletedRejectionSerializer(serializers.Serializer):
    """The 400 body a soft-deleted flag produces, which differs from every other error here.

    Built as a plain response rather than raised, so it carries neither the `type` nor the
    `attr` the exception handler's envelope has.
    """

    success = serializers.BooleanField(help_text="Always `false`.")
    error = serializers.CharField(
        help_text="Human-readable reason, naming the restore the caller has to do before retrying."
    )


class FlagPolicyConflictSerializer(serializers.Serializer):
    """The 400 body a change matching several approval policies produces.

    Raised through the approvals mixin rather than the exception handler, so it carries the
    policies that matched instead of the `type`/`attr` envelope.
    """

    code = serializers.CharField(help_text="Always `policy_conflict`.")
    error = serializers.CharField(help_text="Human-readable reason the change could not be gated.")
    conflicting_policies = serializers.JSONField(help_text="The approval policies that matched this change.")
    guidance = serializers.CharField(help_text="How to split the change so each policy applies on its own.")


class FlagApprovalConflictSerializer(serializers.Serializer):
    """The 409 body an approval policy produces, which differs from every other error here.

    Raised through the approvals mixin rather than the exception handler, so it carries the
    change request it opened instead of the `type`/`attr` envelope.
    """

    code = serializers.CharField(
        help_text="`approval_required` when this call opened the change request, "
        "`change_request_pending` when one was already open for the same action."
    )
    status = serializers.CharField(help_text="Always `approval_required`.")
    detail = serializers.CharField(help_text="Human-readable description of the policy that gated the change.")
    message = serializers.CharField(help_text="Same text as `detail`.")
    resource_type = serializers.CharField(help_text="Resource the change request targets, `feature_flag` here.")
    resource_id = serializers.CharField(help_text="Id of the flag the change request targets.")
    change_request_id = serializers.CharField(help_text="Id of the change request that was opened.")
    change_request = serializers.JSONField(help_text="The change request that was opened, serialized in full.")
    required_approvers = serializers.JSONField(help_text="Who can approve the change request.")


FLAG_VERSION_PRECONDITION_HELP = (
    "The `version` from your most recent read of this flag. The change is refused with 409 if anyone else "
    "changed the flag after that version. A flag written before versioning reads as `null`; send that back "
    "unchanged and it is read as 0, so the value a read returns is always one this accepts."
)


class FeatureFlagSetReleaseConditionRolloutRequestSerializer(serializers.Serializer):
    condition_index = serializers.IntegerField(
        min_value=0,
        help_text=(
            "Zero-based position of the release condition in `filters.groups`, counted from the read that "
            "produced `version`."
        ),
    )
    rollout_percentage = FinitePercentageField(
        min_value=0,
        max_value=100,
        help_text=(
            "Percentage of the users matching that condition who are served the flag, 0 through 100. On a "
            "multivariate flag this is how many matching users get a variant at all, not how the variants "
            "are split between them. Fractional percentages such as 0.5 are accepted, the same as a write "
            "that sends `filters`."
        ),
    )
    version = serializers.IntegerField(min_value=0, allow_null=True, help_text=FLAG_VERSION_PRECONDITION_HELP)


class FeatureFlagSetActiveRequestSerializer(serializers.Serializer):
    version = serializers.IntegerField(
        required=False,
        min_value=0,
        allow_null=True,
        help_text=(
            "The `version` from your most recent read of this flag. Required when the flag's `filters.version` is "
            "2, optional otherwise. When sent, the change is refused with 409 if anyone else changed the flag after "
            "that version. Null is the same as leaving it out."
        ),
    )


class FeatureFlagRestoreVersionRequestSerializer(FeatureFlagRollbackReasonSerializer):
    version = serializers.IntegerField(
        min_value=0,
        allow_null=True,
        help_text=(
            "The flag's current `version`, from your most recent read of it. This is not the version to restore, "
            "which goes in the URL. The restore is refused with 409 if anyone changed the flag after this version. "
            "A flag written before versioning reads as `null`; send that back unchanged and it is read as 0."
        ),
    )


class FeatureFlagRollOutToEveryoneRequestSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=0, allow_null=True, help_text=FLAG_VERSION_PRECONDITION_HELP)
    variant_key = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "The variant every user gets. Required for a multivariate flag and rejected for any other flag, "
            "because a release condition decides who the flag serves and not which variant they get."
        ),
    )


def apply_encrypted_payload_response_form(request: Any, feature_flag_data: dict) -> None:
    """Replace stored ciphertext in a serialized flag with the form the response may carry.

    ``filters`` serializes the stored dict, so every surface returning a flag has to apply this
    or it hands out the raw ciphertext. A personal API key gets plaintext, anything else gets the
    redacted placeholder. Kept in one place because list, retrieve and the lifecycle actions
    each carried their own copy of the same rule, free to drift apart.
    """
    if not feature_flag_data.get("has_encrypted_payloads", False):
        return
    filters = feature_flag_data.get("filters")
    if not isinstance(filters, dict) or "payloads" not in filters:
        # `default_filters()` has no `payloads` key, so the flag can carry the boolean without
        # one. Indexing here raised after the write had committed, leaving the caller a 500 for
        # a change that had already landed and 500ing again on every retry.
        return
    filters["payloads"] = get_decrypted_flag_payloads_protected(request, filters["payloads"])


class FlagLifecycleWriteRequest(ServiceRequest):
    """The request a flag lifecycle action hands to the flag facade.

    The actions are POST but they perform an update, and the write path still branches on the
    method in places. The approval gate's resource-id extraction returns None for POST, so pending
    change requests for different flags collide and the second one is dropped as a duplicate.
    Reporting the write as the PATCH it is avoids that.

    ``data`` stays empty whatever the caller sent. The serializer reads ``version``
    and ``original_flag`` off the request, so a body echoed back from an earlier read could
    otherwise discard the state change and still return 200.

    Everything else defers to the real request, so impersonation attribution and analytics behave
    as they do on any other flag write.
    """

    # A lifecycle write sends no filters, so the serializer's opportunistic legacy-key cleanup
    # would rewrite targeting this caller never touched. Declared here rather than inferred from
    # the request class, mirroring how `is_system` declares intent to the same serializer.
    skip_opportunistic_filter_cleanup = True

    def __init__(self, request: request.Request) -> None:
        self._request = request
        # ServiceRequest.__init__ is skipped on purpose. It assigns a narrow default to every
        # attribute it knows about, and an instance attribute shadows __getattr__, so anything
        # it sets can no longer reach the real request. Setting only what this shim controls
        # keeps the rest delegating, including fields ServiceRequest gains later.
        self.user = request.user
        self.is_system = False
        self.method = "PATCH"
        self.data: dict = {}
        # Not delegated: a request built without session middleware has no `session`, and
        # impersonation detection indexes into it.
        self.session = getattr(request, "session", {})

    def __getattr__(self, name: str) -> Any:
        # Reached only for attributes __init__ does not set, so `method` and `data` always
        # come from this shim rather than the real request.
        if name == "_request":
            raise AttributeError(name)
        return getattr(self._request, name)


class FlagVersionCheckedWriteRequest(FlagLifecycleWriteRequest):
    """The request a flag rollout action, or a toggle that sends `version`, hands to the flag facade.

    ``strict_version_precondition`` makes ``FeatureFlagSerializer`` refuse the write when the
    caller's version is not the current one, under the row lock it already takes. ``version`` is
    the only thing in the body, because the serializer reads it from there and the action has
    already validated it through its own typed request serializer.
    """

    strict_version_precondition = True

    def __init__(self, request: request.Request, *, version: int) -> None:
        super().__init__(request)
        self.data = {"version": version}


def lock_flag_for_write(flag_id: int) -> FeatureFlag:
    """Lock a flag with its stored dependencies and its dependents in the order every flag write uses.

    For a writer that locks the flag itself before it calls the flag serializer. Taking the flag row first would
    reverse the lock order of a serializer write to a flag with a lower dependency id. Call it inside a transaction
    before any other flag lock. Raises `FeatureFlag.DoesNotExist` for a missing flag.
    """
    project_id = (
        FeatureFlag.objects_including_soft_deleted.using(router.db_for_write(FeatureFlag))
        # nosemgrep: idor-lookup-without-team (the id comes from a validated change request or a team-scoped caller)
        .values_list("team__project_id", flat=True)
        .get(id=flag_id)
    )
    locked = FeatureFlagSerializer(context={"project_id": project_id}).lock_flags_with_dependencies([flag_id])
    return locked[flag_id]


class CreateStaticCohortForFlagResponseSerializer(serializers.Serializer):
    cohort = CohortSerializer(
        read_only=True,
        help_text="The new static cohort. It fills with the people the flag matches in the background, so is_calculating is usually still true in this response.",
    )


# ClickHouse cost attribution: this viewset currently has no direct ClickHouse calls —
# all ClickHouse work is delegated to helpers (user_blast_radius.py, flag_analytics.py)
# that already tag their queries. If you add a new ClickHouse query reachable from an
# action on this viewset, wrap it with tag_queries(product=Product.FEATURE_FLAGS,
# feature=Feature.QUERY, team_id=self.team_id) so query_log attribution stays correct.
# See products/feature_flags/backend/user_blast_radius.py for the pattern.
@extend_schema(extensions={"x-product": ProductKey.FEATURE_FLAGS})
class FeatureFlagViewSet(
    FeatureFlagCodeAnalysisMixin,
    ApprovalHandlingMixin,
    TeamAndOrgViewSetMixin,
    AccessControlViewSetMixin,
    TaggedItemViewSetMixin,
    ForbidDestroyModel,
    viewsets.ModelViewSet,
):
    """
    Create, read, update and delete feature flags. [See docs](https://posthog.com/docs/feature-flags) for more information on feature flags.

    If you're looking to use feature flags on your application, you can either use our JavaScript Library or our dedicated endpoint to check if feature flags are enabled for a given user.
    """

    scope_object = "feature_flag"
    # Record a tags change per flag when bulk_update_tags mutates it, matching the single-object path.
    bulk_tag_activity_scope = "FeatureFlag"
    psak_allowed_actions = ["remote_config"]
    request_dependent_scope_actions = frozenset({"user_blast_radius"})
    # Opt the shared TaggedItemViewSetMixin action into feature_flag:write.
    # Other inheritors of the mixin don't extend write actions and so still
    # reject PAT calls — keeps the scope local to this viewset.
    scope_object_write_actions = ["create", "update", "partial_update", "patch", "destroy", "bulk_update_tags"]
    # Use the unfiltered manager so non-list actions (retrieve, update, etc.)
    # can access soft-deleted flags. The list action applies its own
    # deleted=False filter in safely_get_queryset.
    queryset = FeatureFlag.objects_including_soft_deleted.all()
    serializer_class = FeatureFlagSerializer

    def validate_bulk_tag_changes(self, objects: Sequence, tag_action: str, tags: list[str]) -> None:
        """Stop a bulk edit from stripping the last tag off a flag when the project requires one.

        Without this the flags list's bulk tag action defeats the setting in one click, since the
        bulk path writes TaggedItem rows directly and never reaches FeatureFlagSerializer.
        """
        if tag_action == "add" or not objects:
            return

        if not team_requires_flag_tags(self.team_id):
            return

        normalized_tags = normalize_tag_names(tags)
        # Normalize the resolved set: a flag left holding only a blank tag row keeps no real tag,
        # so the edit has to be rejected the same way an empty result is.
        if any(
            not normalize_tag_names(resolve_bulk_tags(current_tag_names(flag), tag_action, normalized_tags))
            for flag in objects
        ):
            raise serializers.ValidationError({"tags": REQUIRE_TAGS_ON_UPDATE_ERROR})

    def _bulk_tagged_flags(self, objects: Sequence) -> QuerySet[FeatureFlag]:
        # Every query runs on the flag write alias, so the version update uses the connection that holds the row locks.
        return FeatureFlag.objects_including_soft_deleted.using(router.db_for_write(FeatureFlag)).filter(
            pk__in=[flag.pk for flag in objects], team__project_id=self.project_id
        )

    def run_bulk_tag_edit[T](self, objects: Sequence, apply: Callable[[], T]) -> T:
        """Lock the flags before the tag transaction starts, and retry the edit once on a deadlock.

        A flag save locks its own row and then takes the team's tag advisory lock, so locking the
        rows here takes the two locks in the same order. Concurrent bulk edits lock in pk order.
        A save that changes a condition also locks the dependent flags of the saved flag before it
        takes the tag lock. If a selected dependent has a lower pk than the saved flag, the two
        requests deadlock and Postgres aborts one of them. The bulk edit is usually the one aborted,
        because it waits for the saved flag first. The retry then waits until the save commits.
        """
        flags = self._bulk_tagged_flags(objects)

        def locked_edit() -> T:
            with transaction.atomic(using=flags.db):
                list(flags.select_for_update(of=("self",)).order_by("pk").values_list("pk"))
                return apply()

        try:
            return locked_edit()
        except OperationalError as err:
            if not isinstance(err.__cause__, DeadlockDetected):
                raise
        return locked_edit()

    def on_bulk_tags_changed(self, objects: Sequence) -> Mapping[Any, list[Change]]:
        """Bump the version of each flag whose tags changed.

        Without the bump, an editor that loaded the flag before the bulk edit saves as up to date,
        and its older tag list overwrites the bulk edit. Version history rebuilds each version from
        the activity entry that records its `version` change, so the bump goes into the bulk entry.
        """
        from products.feature_flags.backend.flag_version_sync import flag_version_change, increment_flag_versions
        from products.feature_flags.backend.flags_cache import enqueue_evaluation_cache_invalidation
        from products.feature_flags.backend.tasks import update_team_flags_cache

        flags = self._bulk_tagged_flags(objects)
        old_versions = increment_flag_versions(flags, editor=cast(User, self.request.user))

        # The update fires no post_save signal. The flags service cache and the local evaluation
        # payload both carry `version`, so this method rebuilds them. A robust callback logs its own
        # failure, so a failure to enqueue one rebuild does not skip the callbacks after it.
        for team_id in {flag.team_id for flag in objects}:
            for rebuild in (enqueue_evaluation_cache_invalidation, update_team_flags_cache.delay):
                transaction.on_commit(functools.partial(rebuild, team_id), using=flags.db, robust=True)

        return {pk: [flag_version_change(old_version)] for pk, old_version in old_versions.items()}

    @extend_schema(request=FeatureFlagCreateRequestSchemaSerializer)
    def create(self, request, *args, **kwargs):
        # The facade is imported inside the method because it imports this module's serializer.
        from products.feature_flags.backend.facade.api import create_flag

        _cache_json_body(request)
        flag = create_flag(
            request.data,
            team=self.team,
            user=request.user,
            request=request,
            serializer_context=self.get_serializer_context(),
        )
        data = self.get_serializer(flag).data
        apply_encrypted_payload_response_form(request, data)
        headers = self.get_success_headers(data)
        return Response(data, status=status.HTTP_201_CREATED, headers=headers)

    @extend_schema(request=FeatureFlagPartialUpdateRequestSchemaSerializer)
    def partial_update(self, request, *args, **kwargs):
        return super().partial_update(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        from products.feature_flags.backend.facade.api import update_flag

        instance = self.get_object()
        _cache_json_body(request)
        flag = update_flag(
            instance,
            request.data,
            team=self.team,
            user=request.user,
            request=request,
            partial=kwargs.pop("partial", False),
            serializer_context=self.get_serializer_context(),
        )
        prefetched_objects = getattr(flag, "_prefetched_objects_cache", None)
        if prefetched_objects:
            prefetched_objects.clear()
        return self._lifecycle_response(flag)

    def _filter_request(self, request: request.Request, queryset: QuerySet) -> QuerySet:
        """Apply filters from request query params to queryset."""
        return self._apply_filters(request.GET.dict(), queryset)

    @functools.cached_property
    def _replay_gates(self) -> ReplayFlagGates:
        """The project's replay gates, scanned once per request.

        `bulk_delete` tests every flag in the batch against these, and `safely_get_queryset` runs
        more than once per request, so both share one scan.
        """
        return replay_gated_flags(self.project_id)

    def safely_get_object(self, queryset: QuerySet) -> FeatureFlag:
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        flag = get_object_or_404(queryset, **{self.lookup_field: self.kwargs[lookup_url_kwarg]})
        _attach_live_experiments([flag])
        return flag

    def safely_get_queryset(self, queryset) -> QuerySet:
        from products.early_access_features.backend.models import EarlyAccessFeature
        from products.feature_flags.backend.models.evaluation_context import FeatureFlagEvaluationContext

        # `features` is serialized on every action (list/retrieve/create/update), and
        # MinimalEarlyAccessFeatureSerializer resolves the assignee's name, so join the
        # assignee relations here rather than only in the list branch.
        queryset = queryset.prefetch_related(
            Prefetch(
                "features",
                queryset=EarlyAccessFeature.objects.select_related("assigned_user", "assigned_role"),
            )
        )

        # Prefetch evaluation contexts to avoid N+1 queries when serializing.
        queryset = queryset.prefetch_related(
            Prefetch(
                "flag_evaluation_contexts",
                queryset=FeatureFlagEvaluationContext.objects.select_related("evaluation_context"),
            )
        )

        if self.action == "list":
            # Only the list page serializes enough flags to earn the scan. Elsewhere the
            # serializer's per-flag fallback costs the same single query, and most detail actions
            # never read the field.
            queryset = queryset.annotate(is_used_in_replay_settings_annotation=self._replay_gates.as_q())

            requested_ids = parse_id_list(self.request.GET.get("ids"), name="ids", parse=int)
            # Soft-deleted flags can be restored, so the list returns them when asked for them, and only them.
            show_deleted = str_to_bool(self.request.GET.get("deleted", False))
            queryset = (
                queryset.filter(deleted=show_deleted)
                .prefetch_related("analytics_dashboards")
                .prefetch_related(
                    Prefetch(
                        "surveys_linked_flag",
                        queryset=Survey.objects.select_related(
                            "linked_flag",
                            "targeting_flag",
                            "internal_targeting_flag",
                        ).prefetch_related("actions"),
                    )
                )
            )

            if requested_ids is not None:
                return (
                    queryset.filter(id__in=requested_ids)
                    .order_by("-created_at")
                    .select_related("created_by", "last_modified_by")
                )

            survey_flag_ids = Survey.get_internal_flag_ids(project_id=self.project_id)
            # nosemgrep: environment-model-scoped-by-project -- feature flags live on the project root team and a tour on any environment of the project can own an internal targeting flag
            product_tour_internal_targeting_flags = ProductTour.all_objects.filter(
                team__project_id=self.project_id, internal_targeting_flag__isnull=False
            ).values_list("internal_targeting_flag_id", flat=True)
            queryset = queryset.exclude(Q(id__in=survey_flag_ids)).exclude(
                Q(id__in=product_tour_internal_targeting_flags)
            )

            # A flag that was archived before it was deleted still belongs in the deleted list.
            queryset = exclude_archived_unless_requested(
                queryset, requested="archived" in self.request.GET or show_deleted
            )

            # add additional filters provided by the client
            queryset = self._filter_request(self.request, queryset)

        order = self.request.GET.get("order", None)
        if order:
            queryset = queryset.order_by(order)
        else:
            queryset = queryset.order_by("-created_at")

        return queryset.select_related("created_by", "last_modified_by")

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "active",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["true", "false", "STALE"],
                description=STALE_ACTIVE_PARAM_DESCRIPTION,
            ),
            OpenApiParameter(
                "created_by_id",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Filter by the user(s) who created the feature flag. Accepts a single user ID, "
                    "or a JSON-encoded / comma-separated list of user IDs to match any of them."
                ),
            ),
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Search by feature flag key or name. Case insensitive. "
                    "Spaces, underscores, and hyphens count as the same separator. "
                    "The words of the term must appear together and in order, so a shorter term matches more flags."
                ),
            ),
            OpenApiParameter(
                "ids",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    f"Comma-separated flag IDs, at most {MAX_LISTED_IDS}. Returns exactly those flags, including "
                    "archived flags and flags that surveys or product tours own. Other filters are ignored, "
                    "and soft-deleted flags are left out unless deleted=true."
                ),
            ),
            OpenApiParameter(
                "key",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by exact feature flag key match. Case insensitive.",
            ),
            OpenApiParameter(
                "type",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["boolean", "multivariant", "experiment", "remote_config"],
            ),
            OpenApiParameter(
                "evaluation_runtime",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=[choice[0] for choice in FeatureFlag.EVALUATION_RUNTIME_CHOICES],
                description="Filter feature flags by their evaluation runtime.",
            ),
            OpenApiParameter(
                "excluded_properties",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="JSON-encoded list of feature flag keys to exclude from the results.",
            ),
            OpenApiParameter(
                "tags",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="JSON-encoded list of tag names to filter feature flags by.",
            ),
            OpenApiParameter(
                "excluded_tags",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="JSON-encoded list of tag names to exclude. Flags carrying any of these tags are filtered out.",
            ),
            OpenApiParameter(
                "archived",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["true", "false"],
                description="Filter by archived state. When omitted, archived flags are excluded.",
            ),
            OpenApiParameter(
                "deleted",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["true", "false"],
                description=(
                    "Pass `true` to list only soft-deleted flags, which can be restored, archived or not. "
                    "When omitted, deleted flags are excluded."
                ),
            ),
            OpenApiParameter(
                "has_evaluation_contexts",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["true", "false"],
                description="Filter feature flags by presence of evaluation contexts. 'true' returns only flags with at least one evaluation context, 'false' returns only flags without.",
            ),
            OpenApiParameter(
                "eligible_for_experiment",
                OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["true"],
                description="When 'true', only return flags that can back an experiment: multivariate with 2-20 variants, or, for a flag with rules, an experiment rule with 2-20 variants. Any other value is ignored.",
            ),
        ]
    )
    def list(self, request, *args, **kwargs):
        if isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication):
            # Add request for analytics only if request coming with personal API key authentication
            increment_local_evaluation_request_counts(self.team.pk)

        response = super().list(request, *args, **kwargs)
        feature_flags_data = response.data.get("results", [])

        is_evaluation_contexts_enabled = EvaluationTagsChecker.is_enabled(request)

        for feature_flag in feature_flags_data:
            if not is_evaluation_contexts_enabled:
                feature_flag["evaluation_contexts"] = []

            apply_encrypted_payload_response_form(request, feature_flag)

        return response

    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        feature_flag_data = response.data

        is_evaluation_contexts_enabled = EvaluationTagsChecker.is_enabled(request)

        if not is_evaluation_contexts_enabled:
            feature_flag_data["evaluation_contexts"] = []

        apply_encrypted_payload_response_form(request, feature_flag_data)

        return response

    @staticmethod
    def _deleted_flag_rejection(feature_flag: FeatureFlag, restore_hint: str) -> Response | None:
        """Refuse a soft-deleted flag.

        The lifecycle actions use this because evaluation reads through a manager that excludes
        deleted rows, so reporting a state change on one would be a success for a flag that serves nobody.
        The rollout actions use it because a filters write on a deleted flag takes effect when it is restored.
        """
        if not feature_flag.deleted:
            return None
        return Response(
            {
                "success": False,
                "error": f"This feature flag has been deleted. Restore it before {restore_hint}.",
            },
            status=400,
        )

    @extend_schema(
        responses={200: DependentFlagSerializer(many=True)},
    )
    @action(methods=["GET"], detail=True, required_scopes=["feature_flag:read"], pagination_class=None)
    def dependent_flags(self, request: request.Request, **kwargs):
        """Get other active flags that depend on this flag."""
        feature_flag: FeatureFlag = self.get_object()
        dependent_flags = self._visible_flags(find_dependent_flags(feature_flag))
        return Response(
            [
                {
                    "id": flag.id,
                    "key": flag.key,
                    "name": flag.name or flag.key,
                }
                for flag in dependent_flags
            ],
            status=200,
        )

    # Lifecycle actions — the typed, single-purpose alternative to PATCH for the two state
    # fields. Each one changes only `active` and/or `archived`. None of them accepts or
    # rewrites `filters`, so a caller no longer reads the flag, mutates one field, and sends
    # the whole targeting object back.
    #
    # Without `version`, that shrinks the lost-update window but does not close it. The
    # serializer saves the instance get_object() loaded, and Django writes every column, so an
    # edit committed between that read and the save is still reverted. A version-sending PATCH
    # has the same hole: the conflict check only fires when the caller's own fields overlap. What these
    # endpoints remove is the caller-held read, which spans as long as the caller takes
    # rather than the inside of one request.
    #
    # Each routes through the flag facade, which writes through FeatureFlagSerializer — the
    # same path PATCH uses, so the approval gate, the dependency guards, cache invalidation
    # and activity logging all apply. The write bumps `version` under a row lock. The
    # stale-write conflict check runs only when the caller sends `version`, which enable and
    # disable accept and a config version 2 flag requires.
    #
    # A flag already in the requested state is returned with no write, so a caller retrying in
    # order cannot bump the version or log a change that did not happen. Two calls racing still
    # both write: the state check runs before the lock, so each bumps the version and the second
    # logs a version-only change.
    #
    # The facade is imported inside each action because it imports this module's serializer.

    def _lifecycle_response(self, feature_flag: FeatureFlag) -> Response:
        data = self.get_serializer(feature_flag).data
        # Unlike retrieve(), this does not blank `evaluation_contexts`: it is a write response
        # and matches partial_update.
        apply_encrypted_payload_response_form(self.request, data)
        return Response(data, status=status.HTTP_200_OK)

    def _set_active(self, request: ValidatedRequest, *, active: bool) -> Response:
        from products.feature_flags.backend.facade.api import set_flag_active, update_flag

        feature_flag: FeatureFlag = self.get_object()
        rejection = self._deleted_flag_rejection(feature_flag, "enabling it" if active else "disabling it")
        if rejection is not None:
            return rejection
        if feature_flag.active == active:
            return self._lifecycle_response(feature_flag)
        version = request.validated_data.get("version")
        if version is None:
            feature_flag = set_flag_active(
                feature_flag,
                active,
                team=self.team,
                user=request.user,
                request=FlagLifecycleWriteRequest(request),
            )
        else:
            # The serializer reads `version` from the request for a config version 1 flag.
            # It reads `version` from the written data for a config version 2 flag, so both carry it.
            self._version_precondition(feature_flag, version)
            feature_flag = update_flag(
                feature_flag,
                {"active": active, "version": version},
                team=self.team,
                user=request.user,
                request=FlagVersionCheckedWriteRequest(request, version=version),
            )
        return self._lifecycle_response(feature_flag)

    @validated_request(
        FeatureFlagSetActiveRequestSerializer,
        responses=flag_lifecycle_responses(
            "The flag is archived, one of the flags it depends on is disabled, a flag it depends "
            "on uses an unsupported configuration format, a cohort it targets has been deleted, or "
            "the flag uses config version 2 and no `version` was sent.",
            version_precondition=True,
        ),
    )
    @action(methods=["POST"], detail=True, required_scopes=["feature_flag:write"])
    def enable(self, request: ValidatedRequest, **kwargs) -> Response:
        """
        Enable a feature flag.

        Sets `active` to true and changes nothing else. Targeting, variants, payloads, tags and
        archived state are left as they are. An archived flag is refused: unarchive it first. A
        flag whose own flag dependencies are disabled or use an unsupported configuration
        format is also refused, as is a flag whose release conditions target a deleted cohort.
        An already-enabled flag is returned unchanged.

        Send the `version` your last read returned. A flag whose `filters.version` is 2 requires
        it, and for any flag a change after that version is refused with 409.
        """
        return self._set_active(request, active=True)

    @validated_request(
        FeatureFlagSetActiveRequestSerializer,
        responses=flag_lifecycle_responses(
            "Another active flag depends on this one, or the flag uses config version 2 and no `version` was sent.",
            version_precondition=True,
        ),
    )
    @action(methods=["POST"], detail=True, required_scopes=["feature_flag:write"])
    def disable(self, request: ValidatedRequest, **kwargs) -> Response:
        """
        Disable a feature flag.

        Sets `active` to false and changes nothing else. Targeting, variants, payloads, tags and
        archived state are left as they are. Refused when other active flags depend on this one.
        An already-disabled flag is returned unchanged.

        A disabled flag stops evaluating for every consumer, including a linked experiment or a
        session replay setting. Read the full definition first to report that impact.

        Send the `version` your last read returned. A flag whose `filters.version` is 2 requires
        it, and for any flag a change after that version is refused with 409.
        """
        return self._set_active(request, active=False)

    @validated_request(
        responses={200: OpenApiResponse(response=FeatureFlagReplicationTargetSerializer(many=True))},
        summary="Sync a flag to the projects it replicates to",
    )
    @action(methods=["POST"], detail=True, required_scopes=["feature_flag:write"], pagination_class=None)
    def sync_replicas(self, request: ValidatedRequest, **kwargs) -> Response:
        """
        Write this flag again to every project it replicates to, as you.

        The sync runs in the background. Read `replication` on the flag for the result: each project shows
        synced, or failed with the reason.
        """
        flag = self.get_object()
        user = cast(User, request.user)
        if not replication_enabled(user, str(self.team.organization_id)):
            raise exceptions.PermissionDenied(REPLICATION_UNAVAILABLE_ERROR)
        targets = replication_targets(flag.pk)
        # The sync writes every target as this user, so a target they can't write would fail where it works now.
        check_can_sync(
            flag.team_id,
            flag.pk,
            user=user,
            reachable_project_ids=reachable_project_ids(
                request, self.team.organization_id, [target.project_id for target in targets]
            ),
        )
        if targets:
            enqueue_sync(flag.pk, acting_user_id=user.pk)
        return Response(FeatureFlagReplicationTargetSerializer(targets, many=True).data)

    @validated_request(
        query_serializer=FeatureFlagReplicationPreviewQuerySerializer,
        responses={200: OpenApiResponse(response=FeatureFlagReplicationPreviewSerializer)},
        summary="Preview the replication of a flag to a project",
    )
    @action(methods=["GET"], detail=True, required_scopes=["feature_flag:read"])
    def replication_preview(self, request: ValidatedRequest, **kwargs) -> Response:
        """
        Show what replicating this flag to a project writes there, next to the flag with the same key that is
        there now, if any. Use it before taking over an existing flag.
        """
        flag = self.get_object()
        if not replication_enabled(cast(User, request.user), str(self.team.organization_id)):
            raise exceptions.PermissionDenied(REPLICATION_UNAVAILABLE_ERROR)
        target = Team.objects.filter(
            pk=request.validated_query_data["target_project_id"], organization_id=self.team.organization_id
        ).first()
        if target is None or not credential_admits_team(request, target.pk, target.organization_id):
            raise exceptions.NotFound(PROJECT_NOT_FOUND_ERROR)
        preview = replication_preview(
            flag.pk,
            team_id=flag.team_id,
            target=target,
            user=cast(User, request.user),
            reveal_encrypted_payloads=isinstance(request.successful_authenticator, PersonalAPIKeyAuthentication),
        )
        return Response(FeatureFlagReplicationPreviewSerializer(preview).data)

    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["feature_flag:write"],
        request=None,
        responses=flag_lifecycle_responses("The flag is enabled and another active flag depends on it."),
    )
    def archive(self, request: request.Request, **kwargs) -> Response:
        """
        Archive a feature flag, hiding it from the default flag list.

        Sets `archived` to true. An archived flag must be disabled, so an enabled flag also gets
        `active` set to false in the same write. Targeting, variants and payloads are left as
        they are, and linked experiment and survey history is preserved. Archiving an enabled
        flag is refused when other active flags depend on it. An already-archived flag is
        returned unchanged.
        """
        from products.feature_flags.backend.facade.api import archive_flag

        feature_flag: FeatureFlag = self.get_object()
        rejection = self._deleted_flag_rejection(feature_flag, "archiving it")
        if rejection is not None:
            return rejection
        if feature_flag.archived:
            return self._lifecycle_response(feature_flag)
        updated = archive_flag(
            feature_flag,
            team=self.team,
            user=request.user,
            request=FlagLifecycleWriteRequest(request),
            disable_if_active=True,
        )
        return self._lifecycle_response(updated)

    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["feature_flag:write"],
        request=None,
        responses=flag_lifecycle_responses(
            "One of the flag's release conditions targets a deleted cohort.", approval_gated=False
        ),
    )
    def unarchive(self, request: request.Request, **kwargs) -> Response:
        """
        Restore an archived feature flag to the default flag list.

        Sets `archived` to false and changes nothing else. The flag stays disabled; enable it
        with a separate call. A flag whose release conditions target a deleted cohort is
        refused: remove that condition first. An already-unarchived flag is returned unchanged.
        """
        from products.feature_flags.backend.facade.api import unarchive_flag

        feature_flag: FeatureFlag = self.get_object()
        rejection = self._deleted_flag_rejection(feature_flag, "unarchiving it")
        if rejection is not None:
            return rejection
        if not feature_flag.archived:
            return self._lifecycle_response(feature_flag)
        updated = unarchive_flag(
            feature_flag, team=self.team, user=request.user, request=FlagLifecycleWriteRequest(request)
        )
        return self._lifecycle_response(updated)

    # Rollout actions. These require `version`, so, like a toggle that sends it, they close the
    # lost-update window rather than only shrinking it: FeatureFlagSerializer compares the
    # caller's `version` under the row lock it already takes, so no edit can land between the
    # check and the save. A transform that leaves `filters` unchanged writes nothing.

    def _version_precondition(self, feature_flag: FeatureFlag, version: int) -> None:
        # Repeated by the serializer under its row lock, which is the check that closes the
        # window. This one runs first so a stale caller never reaches the approval gate, which
        # sits ahead of the lock and would leave a change request for a write it then refuses.
        current_version = feature_flag.version or 0
        if version != current_version:
            raise Conflict(flag_version_conflict_message(version, current_version))

    def _rollout_action(
        self, request: ValidatedRequest, *, deleted_hint: str, transform: Callable[[dict], dict]
    ) -> Response:
        """Apply one rollout transform to the flag this request names.

        Both actions run this sequence, so their concurrency guarantees cannot drift apart. A
        change made to one copy of it would leave the other endpoint weaker while both still
        passed their own tests.
        """
        feature_flag: FeatureFlag = self.get_object()
        rejection = self._deleted_flag_rejection(feature_flag, deleted_hint)
        if rejection is not None:
            return rejection
        # A format change bumps `version`, so the locked precondition refuses one landing after this.
        if detect_config_format(feature_flag.filters).kind != "v1":
            raise exceptions.ValidationError(
                "This flag uses a configuration format that rollout actions cannot modify yet.",
                code="unsupported_config_version",
            )

        # A flag written before versioning reads as null; the precondition normalises the stored
        # side the same way, so a caller can send back exactly what the read returned.
        version = request.validated_data["version"] or 0
        self._version_precondition(feature_flag, version)

        with transaction.atomic():
            # The checks above ran against the instance loaded before the lock, which is a fast
            # path only. The decision below has to be made against this row: a write that lands
            # between the two reads leaves the earlier copy stale, and a transform computed from
            # it can compare equal to filters that no longer exist, which would answer 200 for a
            # change that was never applied.
            locked_flag = FeatureFlag.objects_including_soft_deleted.select_for_update().get(pk=feature_flag.pk)
            # Both answers below serialize this row, and a bare `get()` carries none of the
            # prefetches, annotations and select_related caches the request already loaded.
            _carry_loaded_state(feature_flag, locked_flag)
            # A bulk delete leaves `version` untouched, so the precondition cannot see one that
            # landed since the read. Without this check the write rewrites a deleted flag's
            # filters, and the change takes effect the moment anyone restores it.
            rejection = self._deleted_flag_rejection(locked_flag, deleted_hint)
            if rejection is not None:
                return rejection
            self._version_precondition(locked_flag, version)

            current_filters = locked_flag.get_filters()
            new_filters = transform(current_filters)
            unchanged = new_filters == current_filters

        # Both answers leave the transaction first. The response serializer runs about a dozen
        # queries, so answering inside it would hold the row lock while they ran and make every
        # other writer of this flag wait. The write needs to be outside for a second reason: the
        # approval gate creates a change request and then raises, and a transaction held across
        # it would roll that record back. The write takes the row lock again and repeats the
        # version check, so a change landing in between is refused there rather than applied over.
        if unchanged:
            return self._lifecycle_response(locked_flag)
        return self._lifecycle_response(self._rollout_write(request, locked_flag, new_filters, version))

    def _rollout_write(
        self, request: request.Request, feature_flag: FeatureFlag, filters: dict, version: int
    ) -> FeatureFlag:
        from products.feature_flags.backend.facade.api import update_flag

        return update_flag(
            feature_flag,
            {"filters": filters},
            team=self.team,
            user=request.user,
            request=FlagVersionCheckedWriteRequest(request, version=version),
        )

    @validated_request(
        FeatureFlagSetReleaseConditionRolloutRequestSerializer,
        responses=flag_lifecycle_responses(
            "It has no release condition at that index.",
            version_precondition=True,
        ),
    )
    @action(methods=["POST"], detail=True, required_scopes=["feature_flag:write"])
    def set_release_condition_rollout(self, request: ValidatedRequest, **kwargs) -> Response:
        """
        Set what percentage of one release condition's audience a feature flag is served to.

        Changes `rollout_percentage` on the release condition at `condition_index` and nothing
        else. The condition's property filters, every other condition, the variants, payloads,
        holdout and every remaining field are left as they are.

        Send the `version` your last read returned. A change to the flag after that version is
        refused with 409, because a condition index only names the condition you read. Read the
        flag again and decide the percentage against its current definition.

        On a multivariate flag this sets how many of the matching users get a variant at all. It
        does not change how the variants are split between them.
        """
        data = request.validated_data

        def transform(current_filters: dict) -> dict:
            try:
                return flag_filters.set_release_condition_rollout(
                    current_filters, data["condition_index"], data["rollout_percentage"]
                )
            except IndexError:
                condition_count = len(current_filters.get("groups") or [])
                if condition_count:
                    message = (
                        f"This feature flag has no release condition at index {data['condition_index']}. It has "
                        f"{condition_count}, so the valid indexes are 0 through {condition_count - 1}."
                    )
                else:
                    message = "This feature flag has no release conditions, so there is none to set a percentage on."
                raise exceptions.ValidationError(message)

        return self._rollout_action(request, deleted_hint="changing its rollout", transform=transform)

    @validated_request(
        FeatureFlagRollOutToEveryoneRequestSerializer,
        responses=flag_lifecycle_responses(
            "The flag is gated on early access enrollment, a multivariate flag was sent no variant, "
            "or the variant is not one this flag defines.",
            version_precondition=True,
        ),
    )
    @action(methods=["POST"], detail=True, required_scopes=["feature_flag:write"])
    def roll_out_to_everyone(self, request: ValidatedRequest, **kwargs) -> Response:
        """
        Serve a feature flag to every user.

        Adds a release condition with no property filters at 100% and keeps the existing
        conditions below it. Payloads, holdout and every other field are left as they are. On a
        boolean flag, removing the new condition restores the previous targeting. On a
        multivariate flag the variant distribution is rewritten as well, so removing the
        condition restores the audience but not the old split. A flag that already leads with
        such a condition gains no second one.

        This changes targeting only. A disabled flag still serves nobody, and a holdout is
        evaluated before release conditions, so users in one keep getting the holdout variant
        instead of the rollout. A flag gated on early access enrollment is refused, because that
        gate is evaluated before release conditions too and no targeting change gets past it.

        A multivariate flag needs `variant_key`, and every other flag rejects it. A release
        condition decides who the flag serves, not which variant they get, so rolling a
        multivariate flag out to everyone also gives the named variant 100% of the variant
        distribution and every other variant 0%. To serve everyone and keep the current split
        between variants, update the flag instead.

        Send the `version` your last read returned. A change to the flag after that version is
        refused with 409. Read the flag again and decide the rollout against its current
        definition.
        """
        data = request.validated_data

        def transform(current_filters: dict) -> dict:
            self._reject_enrollment_gated_rollout(current_filters)
            variant_key = self._validated_variant_key(current_filters, data.get("variant_key"))
            return flag_filters.roll_out_to_everyone(current_filters, variant_key=variant_key)

        return self._rollout_action(request, deleted_hint="rolling it out to everyone", transform=transform)

    @staticmethod
    def _reject_enrollment_gated_rollout(current_filters: dict) -> None:
        """Refuse a flag whose early access enrollment decides the answer before targeting does.

        The matcher reads `$feature_enrollment/<key>` ahead of the release conditions and returns
        on the property being present at all, so everyone who ever saw the opt-in keeps the answer
        they already have, whichever way they answered. A catch-all condition would report a full
        rollout those users never get. Clearing the marker is the early access feature's own
        transition to general availability, not a targeting change this action makes.
        """
        if current_filters.get("feature_enrollment") is True:
            raise exceptions.ValidationError(
                "This feature flag is gated on early access enrollment, which is evaluated before its "
                "release conditions, so rolling it out here would not reach anyone who has opted in or "
                "out. Move its early access feature to general availability instead."
            )

    @staticmethod
    def _validated_variant_key(current_filters: dict, variant_key: str | None) -> str | None:
        """Resolve the variant to roll out, or refuse the request.

        A multivariate flag must name one. Without it the variant split stays as it is, which
        serves the flag to everyone and still splits them across variants. That is a plausible
        reading of "roll it out to everyone" and not the one the caller stated, so refusing
        makes the caller say which of the two it means.
        """
        variants = (current_filters.get("multivariate") or {}).get("variants") or []
        if not variants:
            if variant_key:
                raise exceptions.ValidationError(
                    "This feature flag has no variants, so it cannot roll one out. Omit `variant_key`."
                )
            return None
        if not variant_key:
            keys = ", ".join(variant["key"] for variant in variants)
            raise exceptions.ValidationError(
                f"This feature flag is multivariate, so rolling it out to everyone has to name the variant "
                f"everyone gets. Pass one of: {keys}. To serve everyone and keep the current split between "
                f"variants, use a feature flag update instead."
            )
        if not any(variant["key"] == variant_key for variant in variants):
            keys = ", ".join(variant["key"] for variant in variants)
            raise exceptions.ValidationError(f"This feature flag has no variant '{variant_key}'. It defines: {keys}.")
        return variant_key

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "version_number",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                required=True,
                description="The version number to reconstruct.",
            ),
        ],
        responses={
            200: FeatureFlagVersionResponseSerializer,
            400: OpenApiResponse(description=ENCRYPTED_VERSION_HISTORY_UNAVAILABLE),
            404: OpenApiResponse(description="Version not found."),
            422: OpenApiResponse(description="Activity log incomplete; cannot reconstruct this version."),
        },
    )
    @action(
        methods=["GET"],
        detail=True,
        url_path=r"versions/(?P<version_number>[0-9]+)",
        required_scopes=["feature_flag:read"],
    )
    def versions(self, request: request.Request, version_number: str, **kwargs) -> Response:
        feature_flag: FeatureFlag = self.get_object()

        # Only encrypted payloads are withheld. A plaintext remote configuration payload is already
        # served to every SDK through normal flag evaluation, so gating it here protects nothing.
        if feature_flag.has_encrypted_payloads:
            return Response(
                {"detail": ENCRYPTED_VERSION_HISTORY_UNAVAILABLE},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target_version = int(version_number)

        try:
            result = reconstruct_flag_at_version(
                flag=feature_flag,
                target_version=target_version,
                team_id=self.team_id,
            )
        except VersionNotFound as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except VersionHistoryIncomplete as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        # `has_encrypted_payloads` is mutable: a flag can be downgraded to plaintext, which strips
        # ciphertext from the live row but not from the activity log the reconstruction reads. Gate
        # on the reconstructed version's own state so pre-downgrade versions don't return ciphertext.
        if result["has_encrypted_payloads"]:
            return Response(
                {"detail": ENCRYPTED_VERSION_HISTORY_UNAVAILABLE},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(FeatureFlagVersionResponseSerializer(instance=result).data)

    @validated_request(
        FeatureFlagRestoreVersionRequestSerializer,
        parameters=[
            OpenApiParameter(
                "version_number",
                OpenApiTypes.INT,
                location=OpenApiParameter.PATH,
                required=True,
                description="The past version to restore.",
            ),
        ],
        responses={
            **flag_lifecycle_responses(
                "The flag is archived, has encrypted payloads, or uses a configuration format other than 1, or the "
                "past version no longer passes validation, for example because it targets a deleted cohort.",
                version_precondition=True,
            ),
            404: OpenApiResponse(description="Version not found."),
            422: OpenApiResponse(description="Activity log incomplete; cannot reconstruct this version."),
        },
    )
    @action(
        methods=["POST"],
        detail=True,
        url_path=r"versions/(?P<version_number>[0-9]+)/restore",
        required_scopes=["feature_flag:write"],
    )
    def restore_version(self, request: ValidatedRequest, version_number: str, **kwargs) -> Response:
        """
        Restore a past version of a feature flag.

        Sets the flag's release conditions, variants, payloads, name and evaluation options back to
        what they were at `version_number`. Read that version first with the versions endpoint to see
        what will change. The flag's key, its enabled state, and its archived state stay as they are,
        as do tags, evaluation contexts and how its cohorts are defined. The restore is saved as a new
        version, so it can be undone by restoring the version before it.

        Send the flag's current `version`. A change after that version is refused with 409. An
        approval policy that gates the change opens a change request instead. A restore to a version
        that matches the current configuration writes nothing and returns the flag.
        """
        from products.feature_flags.backend.facade.api import update_flag

        deleted_hint = "restoring a past version"
        feature_flag: FeatureFlag = self.get_object()
        rejection = self._deleted_flag_rejection(feature_flag, deleted_hint)
        if rejection is not None:
            return rejection
        version = request.validated_data["version"] or 0
        # Runs before the approval gate so a stale caller never opens a change request for a
        # write the serializer would then refuse under its row lock.
        self._version_precondition(feature_flag, version)
        target_version = int(version_number)

        try:
            with transaction.atomic():
                # The same sequence as `_rollout_action`: the write is computed from the locked row,
                # so a change landing after the read is refused rather than answered as a no-op, and
                # a bulk delete, which leaves `version` untouched, is refused rather than rewritten.
                locked_flag = FeatureFlag.objects_including_soft_deleted.select_for_update().get(pk=feature_flag.pk)
                _carry_loaded_state(feature_flag, locked_flag)
                rejection = self._deleted_flag_rejection(locked_flag, deleted_hint)
                if rejection is not None:
                    return rejection
                self._version_precondition(locked_flag, version)
                restore_write = build_restore_write(locked_flag, target_version)
        except VersionNotFound as e:
            return Response({"detail": str(e)}, status=status.HTTP_404_NOT_FOUND)
        except VersionHistoryIncomplete as e:
            return Response({"detail": str(e)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        # The write leaves the transaction for the reasons `_rollout_action` gives, and takes the
        # row lock again with the same version check.
        if not restore_write:
            return self._lifecycle_response(locked_flag)
        rollback_reason = {
            field: request.validated_data[field] for field in ROLLBACK_REASON_FIELDS if field in request.validated_data
        }
        locked_flag._activity_trigger = Trigger(
            job_type=VERSION_RESTORE_JOB_TYPE,
            job_id=str(target_version),
            payload={"restored_from_version": target_version},
        )
        restored = update_flag(
            locked_flag,
            {**rollback_reason, **restore_write},
            team=self.team,
            user=request.user,
            request=FlagVersionCheckedWriteRequest(request, version=version),
        )
        return self._lifecycle_response(restored)

    @validated_request(
        query_serializer=MyFlagsQuerySerializer,
        responses={
            200: OpenApiResponse(response=MyFlagsResponseListSerializer),
        },
    )
    @action(methods=["GET"], detail=False, pagination_class=None, required_scopes=["feature_flag:read"])
    def my_flags(self, request: request.Request, **kwargs) -> Response:
        if not request.user.is_authenticated:  # for mypy
            raise exceptions.NotAuthenticated()

        # Exclude internal flags (survey targeting and product tour internal flags)
        # These are auto-generated and not user-editable, same as the main flags list
        survey_flag_ids = Survey.get_internal_flag_ids(project_id=self.project_id)
        # nosemgrep: environment-model-scoped-by-project -- feature flags live on the project root team and a tour on any environment of the project can own an internal targeting flag
        product_tour_internal_targeting_flags = ProductTour.all_objects.filter(
            team__project_id=self.project_id, internal_targeting_flag__isnull=False
        ).values_list("internal_targeting_flag_id", flat=True)

        flag_keys = request.validated_query_data.get("flag_keys") or None

        flags_qs = (
            self._flags_the_list_shows(flag_keys)
            .exclude(Q(id__in=survey_flag_ids))
            .exclude(Q(id__in=product_tour_internal_targeting_flags))
        )

        feature_flags = list(
            flags_qs.annotate(
                evaluation_tag_names_agg=ArrayAgg(
                    "flag_evaluation_contexts__evaluation_context__name",
                    filter=Q(flag_evaluation_contexts__isnull=False),
                    distinct=True,
                ),
            ).order_by("-created_at")
        )

        if not feature_flags:
            return Response([])

        # Transfer the bulk-aggregated context names onto _evaluation_tag_names so the
        # serializer answers without a per-flag query (see get_evaluation_contexts).
        for flag in feature_flags:
            flag._evaluation_tag_names = getattr(flag, "evaluation_tag_names_agg", None)

        groups = request.validated_query_data.get("groups", {})
        # Ensure groups is always a dict, not a string
        if isinstance(groups, str):
            groups = json.loads(groups) if groups else {}

        distinct_id = request.user.distinct_id
        if not distinct_id:
            raise exceptions.ValidationError("User distinct_id is required")

        # Authenticated Django UI handler (the flags list in the app), not customer SDK
        # traffic. Pass the internal token so the call bypasses per-team billing.
        # Ask for "all" runtimes (as evaluation_reasons does): the internal request has a
        # python-requests User-Agent, which the flags service reads as a server runtime and
        # would otherwise use to drop client-only flags, reporting them here as false.
        result = get_flags_from_service(
            token=self.team.api_token,
            distinct_id=distinct_id,
            groups=groups,
            flag_keys=flag_keys,
            evaluation_runtime="all",
            internal_request_token=settings.INTERNAL_REQUEST_TOKEN,
        )

        # Result from Rust service is always a dictionary. Parse it to get the flags data.
        flags_data = result.get("flags", {})
        matches = {
            flag_key: (
                flag_data.get("variant") if flag_data.get("variant") is not None else flag_data.get("enabled", False)
            )
            for flag_key, flag_data in flags_data.items()
        }

        all_serialized_flags = MinimalFeatureFlagSerializer(
            feature_flags, many=True, context=self.get_serializer_context()
        ).data
        return Response(
            {
                "feature_flag": feature_flag,
                "value": matches.get(feature_flag["key"], False),
            }
            for feature_flag in all_serialized_flags
        )

    @extend_schema(
        operation_id="feature_flags_bulk_keys_retrieve",
        request=BulkKeysRequestSerializer,
        responses={
            200: OpenApiResponse(response=BulkKeysResponseSerializer),
            400: OpenApiResponse(response=ErrorResponseSerializer, description="Invalid flag IDs provided."),
        },
    )
    @action(methods=["POST"], detail=False, required_scopes=["feature_flag:read"])
    def bulk_keys(self, request: request.Request, **kwargs) -> Response:
        """
        Get feature flag keys by IDs.
        Accepts a list of feature flag IDs and returns a mapping of ID to key.
        """
        flag_ids = request.data.get("ids", [])

        if not flag_ids:
            return Response({"keys": {}})

        # Convert to integers and track invalid IDs
        validated_ids = []
        invalid_ids = []
        for flag_id in flag_ids:
            if isinstance(flag_id, int):
                validated_ids.append(flag_id)
            elif isinstance(flag_id, str) and flag_id.isdigit():
                validated_ids.append(int(flag_id))
            else:
                invalid_ids.append(flag_id)

        # If no valid IDs were provided, return error
        if not validated_ids and flag_ids:
            return Response(
                {"error": "Invalid flag IDs provided"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not validated_ids:
            return Response({"keys": {}})

        flag_ids = validated_ids

        # Prepare response data
        response_data: dict[str, Any] = {"keys": {}}

        # Add warning if there were invalid IDs
        if invalid_ids:
            response_data["warning"] = f"Invalid flag IDs ignored: {invalid_ids}"

        # Filter through per-object ACLs so a caller can't probe IDs to learn keys of flags they've been denied.
        # The queryset is project-scoped (team__project_id) while the AC filter is team-scoped — equivalent today
        # since team_id == project_id, asymmetric only under the deprecated multi-team-per-project ("environments")
        # path being removed.
        queryset = FeatureFlag.objects.filter(id__in=flag_ids, team__project_id=self.project_id)
        queryset = self._filter_collection_by_access_level(queryset)
        flags = queryset.values_list("id", "key")

        # Create mapping of ID to key
        keys_mapping = {str(flag_id): key for flag_id, key in flags}
        response_data["keys"] = keys_mapping

        return Response(response_data)

    def _flags_the_list_shows(self, flag_keys: builtins.list[str] | None) -> QuerySet[FeatureFlag]:
        """The project's undeleted flags that the list endpoint shows this caller, narrowed to `flag_keys` when given.

        This applies the list endpoint's access filter, which `_visible_flags` does not use.
        """
        queryset = self._filter_queryset_by_parents_lookups(FeatureFlag.objects.filter(deleted=False))
        if flag_keys:
            queryset = queryset.filter(key__in=flag_keys)
        return self._filter_collection_by_access_level(queryset)

    def _visible_flags(self, flags: builtins.list[FeatureFlag]) -> builtins.list[FeatureFlag]:
        """The flags the caller can read, in the order given."""
        user = self.request.user
        readable = _narrow_to_readable_flags(
            FeatureFlag.objects.filter(id__in=[flag.id for flag in flags], team__project_id=self.project_id),
            user,
            list_access_filter(user=cast(User, user), team=self.team, resource="feature_flag"),
        )
        readable_ids = set(readable.values_list("id", flat=True))
        return [flag for flag in flags if flag.id in readable_ids]

    def _ids_user_can_edit(self, queryset: QuerySet[FeatureFlag]) -> builtins.list[int]:
        """IDs of the flags in `queryset` that the user can edit, with the same check as the serializer's `get_can_edit`."""
        from products.access_control.backend.facade.user_access_control import access_level_satisfied_for_resource

        # The access check reads created_by_id, so a deferred column costs a query per flag
        flags = list(queryset.only("id", "created_by_id"))
        self.user_access_control.preload_object_access_controls(cast(list, flags))

        editable_ids = []
        for flag in flags:
            user_access_level = self.user_access_control.get_user_access_level(flag)
            if user_access_level and access_level_satisfied_for_resource("feature_flag", user_access_level, "editor"):
                editable_ids.append(flag.id)
        return editable_ids

    @action(methods=["GET"], detail=False, required_scopes=["feature_flag:read"])
    def matching_ids(self, request: request.Request, **kwargs):
        """
        Get IDs of all feature flags matching the current filters.
        Uses the same filtering logic as the list endpoint.
        Returns only IDs that the user has permission to edit.
        """
        # Build queryset with same filtering as list endpoint
        queryset = self.queryset.filter(team__project_id=self.project_id, deleted=False)

        # Exclude internal flags (same as list endpoint)
        survey_flag_ids = Survey.get_internal_flag_ids(project_id=self.project_id)
        # nosemgrep: environment-model-scoped-by-project -- feature flags live on the project root team and a tour on any environment of the project can own an internal targeting flag
        product_tour_internal_targeting_flags = ProductTour.all_objects.filter(
            team__project_id=self.project_id, internal_targeting_flag__isnull=False
        ).values_list("internal_targeting_flag_id", flat=True)
        queryset = queryset.exclude(Q(id__in=survey_flag_ids)).exclude(Q(id__in=product_tour_internal_targeting_flags))

        queryset = exclude_archived_unless_requested(queryset, requested="archived" in self.request.GET)

        # Apply client filters (same filtering as list endpoint)
        queryset = self._filter_request(self.request, queryset)

        # If no access control, fetch IDs directly without loading full rows
        if not self.user_access_control:
            editable_ids = list(queryset.values_list("id", flat=True))
        else:
            editable_ids = self._ids_user_can_edit(queryset)

        return Response(
            {
                "ids": editable_ids,
                "total": len(editable_ids),
            }
        )

    @extend_schema(
        request=BulkDeleteRequestSerializer,
        responses={
            200: OpenApiResponse(response=BulkDeleteResponseSerializer),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description="Invalid input — e.g., both filters and ids supplied, neither supplied, or unknown filter keys.",
            ),
        },
    )
    @action(methods=["POST"], detail=False, required_scopes=["feature_flag:write"])
    def bulk_delete(self, request: request.Request, **kwargs: Any) -> Response:
        """
        Bulk delete feature flags by filter criteria or explicit IDs.

        Accepts either:
        - {"filters": {...}} - Same filter params as list endpoint (search, active, type, etc.)
        - {"ids": [...]} - Explicit list of flag IDs (no limit)

        Returns same format as bulk_delete for UI compatibility.

        Config version 1 flags are deleted with batched updates, and cache invalidation
        runs once at the end. Config version 2 flags are deleted one at a time through
        ``update_flag``. Each one bumps its ``version`` and commits on its own.
        """
        from django.utils import timezone

        from posthog.models.activity_logging.activity_log import LogActivityEntry, bulk_log_activity
        from posthog.tasks.remote_config import update_team_remote_config

        from products.feature_flags.backend.flags_cache import enqueue_evaluation_cache_invalidation
        from products.feature_flags.backend.tasks import update_team_flags_cache

        filters = request.data.get("filters", {})
        explicit_ids = request.data.get("ids", [])

        if filters and explicit_ids:
            return Response(
                {"error": "Provide either filters or ids, not both"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not filters and not explicit_ids:
            return Response(
                {"error": "Must provide either filters or ids"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Validate filter keys against allowlist to prevent accidental mass deletion
        if filters:
            valid_filter_keys = set(BulkDeleteFiltersSerializer().fields.keys())
            unknown_keys = set(filters.keys()) - valid_filter_keys
            if unknown_keys:
                return Response(
                    {"error": f"Unknown filter keys: {', '.join(sorted(unknown_keys))}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Build base queryset
        queryset = self.queryset.filter(team__project_id=self.project_id, deleted=False)

        # Exclude internal flags (same as list/matching_ids endpoints)
        # The stale-flags health check mirrors this guard's reference checks in
        # products/feature_flags/backend/temporal/health_checks/stale_flags.py. Keep the two in step.
        survey_flag_ids = Survey.get_internal_flag_ids(project_id=self.project_id)
        # nosemgrep: environment-model-scoped-by-project -- feature flags live on the project root team and a tour on any environment of the project can own an internal targeting flag
        product_tour_internal_targeting_flags = ProductTour.all_objects.filter(
            team__project_id=self.project_id, internal_targeting_flag__isnull=False
        ).values_list("internal_targeting_flag_id", flat=True)
        queryset = queryset.exclude(Q(id__in=survey_flag_ids)).exclude(Q(id__in=product_tour_internal_targeting_flags))

        if filters:
            # Match the list endpoint's semantics: archived flags are not deleted by
            # filter-based bulk deletion unless explicitly requested.
            queryset = exclude_archived_unless_requested(queryset, requested="archived" in filters)
            # Apply filters from request body (same logic as _filter_request but from dict)
            queryset = self._apply_filters(filters, queryset)
        else:
            # Validate and convert IDs
            validated_ids = []
            invalid_ids = []
            for flag_id in explicit_ids:
                if isinstance(flag_id, int):
                    validated_ids.append(flag_id)
                elif isinstance(flag_id, str) and flag_id.isdigit():
                    validated_ids.append(int(flag_id))
                else:
                    invalid_ids.append(flag_id)

            if not validated_ids and not invalid_ids:
                return Response(
                    {"error": "No flag IDs provided"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            queryset = queryset.filter(id__in=validated_ids)

        # Apply access control - filter to only editable flags
        if self.user_access_control:
            # Filter the existing queryset to only editable flags (preserves all exclusions)
            queryset = queryset.filter(id__in=self._ids_user_can_edit(queryset))

        # Prefetch related data for validation (only for flags we'll actually process)
        queryset = queryset.prefetch_related("features", "experiment_set")
        flags_list = list(queryset)

        # Batch query for dependent flags
        dependent_flags_map = find_dependent_flags_batch(flags_list)

        deleted = []
        errors = []

        # Add errors for invalid or missing IDs (only for ID-based deletion)
        if explicit_ids:
            found_ids = {flag.id for flag in flags_list}
            for flag_id in explicit_ids:
                if not isinstance(flag_id, int) and not (isinstance(flag_id, str) and flag_id.isdigit()):
                    errors.append({"id": flag_id, "reason": "Invalid flag ID format"})
                else:
                    # Convert to int for comparison if it's a string
                    numeric_id = int(flag_id) if isinstance(flag_id, str) else flag_id
                    if numeric_id not in found_ids:
                        errors.append({"id": numeric_id, "reason": "Flag not found"})

        # Separate flags into those that pass validation vs those that don't
        # Also track which need key renames (have deleted experiments)
        flags_to_delete_normal: list[FeatureFlag] = []
        flags_to_delete_with_rename: list[FeatureFlag] = []
        v2_flags: list[tuple[FeatureFlag, dict]] = []
        activity_log_entries: list[LogActivityEntry] = []

        current_user = request.user if request.user.is_authenticated else None
        was_impersonated = is_impersonated(request)

        for flag in flags_list:
            flag_id = flag.id

            # Check for linked early access features
            if len(list(flag.features.all())) > 0:
                errors.append(
                    {
                        "id": flag_id,
                        "key": flag.key,
                        "reason": "Cannot delete a feature flag that is in use with early access features",
                    }
                )
                continue

            # Check for linked running experiments. Draft/stopped/completed experiments
            # may keep the flag so their historical results are preserved; only a
            # currently running experiment blocks deletion.
            running_experiments = [exp for exp in flag.experiment_set.all() if not exp.deleted and exp.is_running]
            if running_experiments:
                experiment_names = ", ".join(f'"{exp.name}" (ID: {exp.id})' for exp in running_experiments)
                errors.append(
                    {
                        "id": flag_id,
                        "key": flag.key,
                        "reason": f"Cannot delete a feature flag linked to running experiment(s): {experiment_names}",
                    }
                )
                continue

            # Check for dependent flags
            dependent_flags = dependent_flags_map.get(flag_id, [])
            if dependent_flags:
                readable = self._visible_flags(dependent_flags)
                dependent_flag_names = [f"{f.key} (ID: {f.id})" for f in readable[:3]]
                if len(readable) > 3:
                    dependent_flag_names.append(f"and {len(readable) - 3} more")
                if len(readable) < len(dependent_flags):
                    dependent_flag_names.append("other flags you don't have access to")
                errors.append(
                    {
                        "id": flag_id,
                        "key": flag.key,
                        "reason": f"Cannot delete because other flags depend on it: {', '.join(dependent_flag_names)}",
                    }
                )
                continue

            # Deleting a flag a team gates recording on stops that team recording, and the
            # tombstone rename below fires no signal to relink them.
            if self._replay_gates.gates(flag):
                errors.append(
                    {
                        "id": flag_id,
                        "key": flag.key,
                        "reason": REPLAY_GATE_DELETE_ERROR,
                    }
                )
                continue

            # Flag passes validation - capture rollout state before deletion
            checker = FeatureFlagStatusChecker(feature_flag=flag)
            rollout_info = _get_flag_rollout_info(flag, checker)
            old_key = flag.key
            entry = {"id": flag_id, "key": old_key, **rollout_info}

            if detect_config_format(flag.filters).kind == "v2":
                v2_flags.append((flag, entry))
                continue

            # Rename the key if the flag is linked to any experiment, to free it up.
            # Use the prefetched experiment_set cache (see queryset above) rather than
            # .exists(), which would issue a fresh query per flag.
            has_linked_experiments = bool(flag.experiment_set.all())
            if has_linked_experiments:
                flags_to_delete_with_rename.append(flag)
            else:
                flags_to_delete_normal.append(flag)

            # Prepare activity log entry
            activity_log_entries.append(
                LogActivityEntry(
                    organization_id=self.team.organization_id,
                    team_id=flag.team_id,
                    user=current_user,
                    was_impersonated=was_impersonated,
                    item_id=flag.id,
                    scope="FeatureFlag",
                    activity="deleted",
                    detail=Detail(changes=[], name=old_key),
                )
            )

            deleted.append(entry)

        # Perform bulk database updates
        # Using queryset.update() instead of individual saves means Django signals don't fire.
        # The signals (feature_flag_changed_flags_cache, feature_flag_changed, etc.)
        # all do cache invalidation, which we handle manually below - once for all flags
        # instead of once per flag.
        now_timestamp = timezone.now()

        if flags_to_delete_normal or flags_to_delete_with_rename:
            sample_flag = flags_to_delete_normal[0] if flags_to_delete_normal else flags_to_delete_with_rename[0]
            team_id = sample_flag.team_id

            with transaction.atomic():
                if flags_to_delete_normal:
                    normal_ids = [f.id for f in flags_to_delete_normal]
                    FeatureFlag.objects.filter(id__in=normal_ids, team_id=team_id).update(
                        deleted=True,
                        last_modified_by=current_user,
                        updated_at=now_timestamp,
                    )

                # Flags with soft-deleted experiments need key rename - use bulk_update
                # to update all flags in a single query with per-flag key values
                if flags_to_delete_with_rename:
                    for flag in flags_to_delete_with_rename:
                        flag.deleted = True
                        flag.last_modified_by = current_user
                        flag.updated_at = now_timestamp
                        flag.key = flag.tombstoned_key()
                    FeatureFlag.objects.bulk_update(
                        flags_to_delete_with_rename,
                        ["deleted", "last_modified_by", "updated_at", "key"],
                    )

                detach_replicas_of_sources(
                    flag.id
                    for flag in [*flags_to_delete_normal, *flags_to_delete_with_rename]
                    if flag.is_replication_source
                )

                if activity_log_entries:
                    bulk_log_activity(activity_log_entries)

                # Cache invalidation - same work the signals would do, but once instead of N times
                def invalidate_caches():
                    enqueue_evaluation_cache_invalidation(team_id)
                    update_team_flags_cache.delay(team_id)
                    update_team_remote_config.delay(team_id)

                transaction.on_commit(invalidate_caches)

        # Outside the transaction above: the facade requires gated writes like `update_flag` to run
        # outside any transaction, so each config version 2 flag commits on its own.
        if v2_flags:
            from products.feature_flags.backend.facade.api import update_flag

            for flag, entry in v2_flags:
                try:
                    update_flag(
                        flag,
                        {"deleted": True, "version": flag.version or 0},
                        team=self.team,
                        user=request.user,
                        request=FlagLifecycleWriteRequest(request),
                        serializer_context=self.get_serializer_context(),
                    )
                except exceptions.APIException as exc:
                    errors.append({"id": flag.id, "key": flag.key, "reason": first_error_message(exc.detail)})
                else:
                    deleted.append(entry)

        return Response(
            {
                "deleted": deleted,
                "errors": errors,
            }
        )

    def _apply_filters(self, filters: dict, queryset: QuerySet) -> QuerySet:
        """
        Apply filters to queryset.

        Handles both string values (from URL query params) and native Python types (from JSON body).
        Used by both _filter_request and bulk_delete endpoints.
        """

        for key, value in filters.items():
            if key == "active":
                queryset = filter_flags_by_active_param(queryset, value)
            elif key == "archived":
                queryset = queryset.filter(archived=str_to_bool(value))
            elif key == "created_by_id":
                user_ids = parse_created_by_ids(value)
                if user_ids:
                    queryset = queryset.filter(created_by_id__in=user_ids)
            elif key == "search":
                if isinstance(value, str):
                    value = value.strip()
                    if value:
                        # Limit search term length for performance safety
                        if len(value) > 200:
                            raise serializers.ValidationError("Search term cannot exceed 200 characters")

                        # Treat spaces, hyphens, and underscores as one separator class, so a pasted
                        # MY_FLAG_KEY finds my-flag-key. A query of only separators has no parts, and an empty
                        # join matches every flag, which bulk_delete would then delete, so match it literally.
                        # A leading or trailing separator stays required, so _prod does not find production.
                        parts = [part for part in re.split(r"[\s\-_]+", value) if part]
                        if parts:
                            regex_pattern = r"[\s\-_]*".join(re.escape(part) for part in parts)
                            if re.match(r"[\s\-_]", value):
                                regex_pattern = r"[\s\-_]" + regex_pattern
                            if re.search(r"[\s\-_]$", value):
                                regex_pattern += r"[\s\-_]"
                        else:
                            regex_pattern = re.escape(value)
                        queryset = queryset.filter(
                            Q(key__iregex=regex_pattern)
                            | Q(name__iregex=regex_pattern)
                            | Q(experiment__name__iregex=regex_pattern, experiment__deleted=False)
                        ).distinct()
            elif key == "key":
                if isinstance(value, str):
                    value = value.strip()
                    if value:
                        queryset = queryset.filter(key__iexact=value)
            elif key == "type":
                if value == "boolean":
                    queryset = queryset.filter(
                        Q(filters__multivariate__variants__isnull=True) | Q(filters__multivariate__variants=[])
                    )
                elif value == "multivariant":
                    queryset = queryset.filter(
                        Q(filters__multivariate__variants__isnull=False) & ~Q(filters__multivariate__variants=[])
                    )
                elif value == "experiment":
                    queryset = queryset.filter(~Q(experiment__isnull=True))
                elif value == "remote_config":
                    queryset = queryset.filter(is_remote_configuration=True)
            elif key == "evaluation_runtime":
                queryset = queryset.filter(evaluation_runtime=value)
            elif key == "excluded_properties":
                try:
                    # Handle both list and JSON string
                    excluded_keys = (
                        value if isinstance(value, list) else json.loads(value) if isinstance(value, str) else []
                    )
                    if excluded_keys:
                        queryset = queryset.exclude(key__in=excluded_keys)
                except (json.JSONDecodeError, TypeError):
                    pass
            elif key == "tags":
                try:
                    # Handle both list and JSON string
                    tags = value if isinstance(value, list) else json.loads(value) if isinstance(value, str) else []
                    if tags:
                        queryset = queryset.filter(tagged_items__tag__name__in=tagify_filter(tags)).distinct()
                except (json.JSONDecodeError, TypeError):
                    pass
            elif key == "excluded_tags":
                try:
                    # Handle both list and JSON string
                    excluded_tags = (
                        value if isinstance(value, list) else json.loads(value) if isinstance(value, str) else []
                    )
                    if excluded_tags:
                        # Exclude by ID subquery so a flag carrying both an excluded and a
                        # non-excluded tag is still reliably filtered out.
                        flags_with_excluded_tags = FeatureFlag.objects.filter(
                            team__project_id=self.project_id,
                            tagged_items__tag__name__in=tagify_filter(excluded_tags),
                        ).values("pk")
                        queryset = queryset.exclude(pk__in=flags_with_excluded_tags)
                except (json.JSONDecodeError, TypeError):
                    pass
            elif key == "has_evaluation_contexts":
                queryset = queryset.annotate(eval_tag_count=Count("flag_evaluation_contexts"))
                if str_to_bool(value):
                    queryset = queryset.filter(eval_tag_count__gt=0)
                else:
                    queryset = queryset.filter(eval_tag_count=0)
            elif key == "eligible_for_experiment":
                if str_to_bool(value):
                    # Subquery so this works on plain QuerySets too (e.g. objects_including_soft_deleted).
                    queryset = queryset.filter(
                        pk__in=FeatureFlag.objects.filter(team__project_id=self.project_id)
                        .eligible_for_experiment()
                        .values("pk")
                    )

        return queryset

    @validated_request(
        query_serializer=EvaluationReasonsQuerySerializer,
        responses={
            200: OpenApiResponse(response=EvaluationReasonsResponseSerializer()),
            502: OpenApiResponse(response=ErrorResponseSerializer, description="Flag evaluation service error"),
            503: OpenApiResponse(
                response=ErrorResponseSerializer, description="Flag evaluation service temporarily unavailable"
            ),
        },
        examples=[
            OpenApiExample(
                "Evaluation Reasons Response",
                description="Example response showing evaluation results for multiple feature flags",
                response_only=True,
                value={
                    "new-signup-flow": {
                        "value": True,
                        "evaluation": {
                            "reason": "condition_match",
                            "condition_index": 0,
                        },
                    },
                    "dark-mode": {
                        "value": "variant-a",
                        "evaluation": {
                            "reason": "condition_match",
                            "condition_index": 1,
                        },
                    },
                    "beta-features": {
                        "value": False,
                        "evaluation": {
                            "reason": "no_condition_match",
                            "condition_index": None,
                        },
                    },
                },
            )
        ],
    )
    @action(methods=["GET"], detail=False, required_scopes=["feature_flag:read"])
    def evaluation_reasons(self, request: request.Request, **kwargs) -> Response:
        distinct_id = request.validated_query_data["distinct_id"]
        groups = request.validated_query_data.get("groups", {})
        # Ensure groups is always a dict, not a string
        if isinstance(groups, str):
            groups = json.loads(groups) if groups else {}

        flag_keys = request.validated_query_data.get("flag_keys") or None

        # PostHog UI debug endpoint, not customer SDK traffic. Pass the internal
        # token so the call bypasses per-team billing. Retry the transient
        # connection blips (the service occasionally times out or refuses the
        # connection) and turn a persistent failure into a clean error instead of
        # an unhandled 500, so the person-profile flags tab can show a retry
        # affordance rather than an empty table that looks like "no flags".
        try:
            result = get_flags_from_service(
                token=self.team.api_token,
                distinct_id=distinct_id,
                groups=groups,
                flag_keys=flag_keys,
                evaluation_runtime="all",
                internal_request_token=settings.INTERNAL_REQUEST_TOKEN,
                max_retries=2,
            )
        except RETRYABLE_FLAGS_SERVICE_EXCEPTIONS as e:
            logger.warning("evaluation_reasons flags service call failed: %s", e)
            capture_exception(e)
            return Response(
                {"error": "Feature flag evaluation service is temporarily unavailable. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except (requests.exceptions.HTTPError, requests.exceptions.JSONDecodeError) as e:
            # A non-2xx response or an unparseable body from the flags service — a real
            # upstream failure, not the "will probably clear on retry" case above, so it
            # gets its own status rather than being folded into the 503.
            logger.warning("evaluation_reasons flags service returned an invalid response: %s", e)
            capture_exception(e)
            return Response(
                {"error": "Feature flag evaluation service returned an unexpected response."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except requests.exceptions.RequestException as e:
            # Any other requests failure (SSLError, ProxyError, InvalidSchema, ...) is still an
            # upstream availability problem, not a "no flags" state — surface the same 503 as
            # the retryable case above rather than letting it bubble up as an unhandled 500.
            logger.warning("evaluation_reasons flags service call failed: %s", e)
            capture_exception(e)
            return Response(
                {"error": "Feature flag evaluation service is temporarily unavailable. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        # Result from Rust service is always a dictionary with a "flags" key. Parse it to get the flags data.
        flags_data = result.get("flags", {})
        flags_with_evaluation_reasons = {}

        visible_flags = dict(self._flags_the_list_shows(flag_keys).values_list("key", "active"))

        for flag_key, flag_data in flags_data.items():
            if flag_key not in visible_flags:
                continue
            value = (
                flag_data.get("variant") if flag_data.get("variant") is not None else flag_data.get("enabled", False)
            )

            reason_data = flag_data.get("reason", {})
            flags_with_evaluation_reasons[flag_key] = {
                "value": value,
                "evaluation": {
                    "reason": reason_data.get("code", "unknown"),
                    "condition_index": reason_data.get("condition_index"),
                    "description": reason_data.get("description"),
                },
            }

        disabled_flags = [key for key, active in visible_flags.items() if not active]

        for flag_key in disabled_flags:
            flags_with_evaluation_reasons[flag_key] = {
                "value": False,
                "evaluation": {
                    "reason": "disabled",
                    "condition_index": None,
                },
            }

        return Response(flags_with_evaluation_reasons)

    def dangerously_get_required_scopes(self, request, view) -> Optional[builtins.list[str]]:
        # Sizing a condition counts persons (or groups) by their property values, so a key also needs
        # the scope that reads them.
        if self.action == "user_blast_radius":
            data = request.data if isinstance(request.data, dict) else {}
            condition = data.get("condition")
            properties = condition.get("properties") if isinstance(condition, dict) else None
            return [
                "feature_flag:read",
                *blast_radius_data_scopes(properties, is_group=data.get("group_type_index") is not None),
            ]
        return super().dangerously_get_required_scopes(request, view)

    @extend_schema(
        request=UserBlastRadiusRequestSerializer,
        responses={200: UserBlastRadiusResponseSerializer},
    )
    @action(methods=["POST"], detail=False)
    def user_blast_radius(self, request: request.Request, **kwargs):
        if "condition" not in request.data:
            raise exceptions.ValidationError("Missing condition for which to get blast radius")

        condition = request.data.get("condition") or {}
        _validate_blast_radius_property_types(condition)
        # The query also reads filter_test_accounts, which adds the team's test account filters,
        # and the check above doesn't see those.
        condition = {"properties": condition.get("properties")}
        group_type_index = request.data.get("group_type_index", None)
        user = cast(Optional[User], request.user)

        if group_type_index is None and use_blast_radius_query_v2(self.team):
            result = get_person_blast_radius_v2(self.team, condition, user=user)
        else:
            result = get_user_blast_radius(self.team, condition, group_type_index, user=user)

        return Response({"affected": result.affected, "total": result.total})

    @extend_schema(request=None, responses={201: CreateStaticCohortForFlagResponseSerializer})
    @action(methods=["POST"], detail=True)
    def create_static_cohort_for_flag(self, request: request.Request, **kwargs):
        feature_flag = self.get_object()
        feature_flag_key = feature_flag.key
        cohort_serializer = CohortSerializer(
            data={
                "is_static": True,
                "key": feature_flag_key,
                # flagCohortNamePrefix in featureFlagLogic.ts matches this name to reuse the cohort. Rename both together.
                "name": f"Users with feature flag {feature_flag_key} enabled at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                "is_calculating": True,
            },
            context={
                "request": request,
                "team": self.team,
                "team_id": self.team_id,
                "from_feature_flag_key": feature_flag_key,
            },
        )

        cohort_serializer.is_valid(raise_exception=True)
        cohort_serializer.save()
        return Response({"cohort": cohort_serializer.data}, status=201)

    @extend_schema(operation_id="feature_flags_all_activity_retrieve")
    @validated_request(
        query_serializer=ActivityQuerySerializer,
        responses={
            200: OpenApiResponse(response=ActivityLogPaginatedResponseSerializer),
        },
    )
    @action(
        methods=["GET"],
        url_path="activity",
        detail=False,
        required_scopes=["activity_log:read"],
    )
    def all_activity(self, request: request.Request, **kwargs):
        limit = request.validated_query_data["limit"]
        page = request.validated_query_data["page"]

        activity_page = load_activity(scope="FeatureFlag", team_id=self.team_id, limit=limit, page=page)

        return activity_page_response(activity_page, limit, page, request)

    @extend_schema(
        responses={200: FeatureFlagStatusResponseSerializer},
    )
    @action(methods=["GET"], detail=True, required_scopes=["feature_flag:read"])
    def status(self, request: request.Request, **kwargs):
        feature_flag = self.get_object()

        checker = FeatureFlagStatusChecker(
            feature_flag=feature_flag,
        )
        flag_status, reason = checker.get_status()
        rollout = checker.get_rollout_summary(feature_flag)

        # Route through the declared serializer so it is the single source of truth for the
        # response shape and the dataclass cannot silently drift from the OpenAPI/MCP schema.
        response = FeatureFlagStatusResponseSerializer(
            {
                "status": flag_status,
                "reason": reason,
                "reason_states_rollout": checker.reason_states_rollout,
                "rollout": asdict(rollout),
            }
        )
        return Response(response.data, status=status.HTTP_200_OK)

    @validated_request(
        request_serializer=FeatureFlagTestEvaluationRequestSerializer,
        responses={
            200: OpenApiResponse(response=FeatureFlagTestEvaluationResponseSerializer),
            400: OpenApiResponse(response=ErrorResponseSerializer, description="Invalid parameters"),
            404: OpenApiResponse(response=ErrorResponseSerializer, description="Person not found"),
            500: OpenApiResponse(response=ErrorResponseSerializer, description="Server error"),
            502: OpenApiResponse(response=ErrorResponseSerializer, description="Flag evaluation service error"),
            503: OpenApiResponse(response=ErrorResponseSerializer, description="Person lookup service unavailable"),
        },
    )
    @action(
        methods=["POST"],
        detail=True,
        required_scopes=["feature_flag:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def test_evaluation(self, request: request.Request, **kwargs):
        """
        Test feature flag evaluation against a specific user at an optional point in time.

        This endpoint allows testing how a feature flag would evaluate for a specific user,
        optionally at a historical timestamp. When a timestamp is provided, both the flag
        conditions and person properties are evaluated as they existed at that time.
        """
        feature_flag = self.get_object()

        # Extract validated data - prioritize person_id over distinct_id
        distinct_id = request.validated_data.get("distinct_id")
        person_id = request.validated_data.get("person_id")
        timestamp = request.validated_data.get("timestamp")
        groups = request.validated_data.get("groups") or {}

        # The identifier we were asked to resolve. Logged on every failure path below so a
        # personhog RPC outage, a genuinely missing person, and bad input can be told apart
        # instead of collapsing into one opaque 500 (which left this endpoint's failures
        # unclassifiable in tool-call telemetry).
        identifier_type = "person_id" if person_id else "distinct_id"
        identifier_value = person_id or distinct_id
        log_context = {
            "team_id": self.team_id,
            "feature_flag_id": feature_flag.id,
            "identifier_type": identifier_type,
            "identifier_value": identifier_value,
        }

        # Resolve person and distinct_ids
        try:
            person, distinct_ids = get_person_and_distinct_ids_for_identifier(
                team_id=self.team_id, distinct_id=distinct_id, person_id=person_id
            )
        except ValueError as e:
            # Bad input shape (both identifiers, neither, or an empty value) — caller error, not a fault.
            logger.warning("Invalid identifier for flag test evaluation: %s", e, extra=log_context)
            return Response({"error": "Invalid parameters"}, status=status.HTTP_400_BAD_REQUEST)
        except grpc.RpcError as e:
            # personhog is unreachable/erroring. This is a transient dependency failure, not a
            # missing person or bad input, so surface a distinct retryable 503 rather than a 500.
            logger.exception("personhog RPC failed resolving person for flag test evaluation", extra=log_context)
            capture_exception(e)
            return Response(
                {"error": "Person lookup service temporarily unavailable. Please retry."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as e:
            logger.exception("Unexpected error resolving person for flag test evaluation", extra=log_context)
            capture_exception(e)
            return Response({"error": "Failed to resolve person"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        if not person or not distinct_ids:
            # A person may legitimately not exist yet. Server-to-server and webhook
            # automations commonly evaluate with a synthetic distinct_id plus the
            # ``groups`` param and never identify a person, so group-only and
            # rollout-by-distinct_id conditions must still be evaluable. When the caller
            # gave us a distinct_id, fall through with it (empty person properties);
            # only fail when a person_id we couldn't resolve was supplied, since then
            # there is no distinct_id to bucket on.
            if distinct_id:
                person = None
                distinct_ids = [distinct_id]
            else:
                return Response(
                    {"detail": f"Person not found for person_id: {person_id}"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        # Prefer the caller-provided distinct_id for evaluation when it resolves to this person,
        # since rollout/variant assignment can depend on the exact distinct_id used.
        # If person_id was provided, pick the lexicographically smallest distinct_id so the
        # choice is stable across calls — proto_person_to_model / the ORM don't guarantee order.
        evaluation_distinct_id = distinct_id if distinct_id and distinct_id in distinct_ids else sorted(distinct_ids)[0]
        person_properties: dict[str, Any] = {}

        # Mirror the versions endpoint: encrypted payloads are only served through
        # /remote_config, which handles decryption. The reconstructed override would
        # otherwise hand the flags service the stored ciphertext for a flag that the
        # team's flag list deliberately excludes, and the evaluation response would
        # echo it back as the payload.
        if timestamp and feature_flag.has_encrypted_payloads:
            return Response(
                {"error": ENCRYPTED_HISTORICAL_EVALUATION_UNAVAILABLE},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Build person properties at timestamp if provided
        if timestamp:
            try:
                # Tag the ClickHouse call so query_log attribution stays correct.
                tag_queries(product=Product.FEATURE_FLAGS, feature=Feature.QUERY, team_id=self.team_id)
                lower_bound = timestamp - timedelta(days=730)
                if feature_flag.created_at:
                    lower_bound = min(max(lower_bound, feature_flag.created_at), timestamp)
                person_properties = build_person_properties_at_time(
                    team=self.team,
                    timestamp=timestamp,
                    distinct_ids=distinct_ids,
                    include_set_once=True,
                    lower_bound=lower_bound,
                )
            except ValueError as e:
                # Our own validation (invalid timestamp shape, naive datetime, etc.) —
                # Validation failures should be logged server-side, but return a generic
                # message to avoid exposing internal exception details to API callers.
                logger.warning("Invalid timestamp input for flag %s: %s", feature_flag.key, e)
                return Response(
                    {"error": "Invalid timestamp format."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except Exception:
                # ClickHouse / infra failures keep the generic 500 but log the real cause.
                logger.exception("Failed to build person properties at timestamp for flag %s", feature_flag.key)
                return Response(
                    {"error": "Failed to build person properties at specified timestamp."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
        else:
            # Use current person properties (empty when the identity has no person yet)
            person_properties = (person.properties or {}) if person else {}

        # If timestamp is provided, reconstruct the flag at that point in time.
        # ``evaluation_filters`` is what we hand to _filter_person_properties_for_flag
        # and what the Rust override payload's "filters" entry comes from.
        evaluation_filters: dict[str, Any] = feature_flag.filters or {}
        reconstructed_flag_data: Optional[dict[str, Any]] = None
        if timestamp:
            try:
                # Reconstruct the flag at the timestamp using the efficient single-pass method
                reconstructed_flag_data = reconstruct_flag_at_timestamp(
                    flag=feature_flag,
                    timestamp=timestamp,
                    team_id=self.team_id,
                )
                # `has_encrypted_payloads` is mutable: a flag downgraded to plaintext keeps
                # ciphertext in the activity log the reconstruction reads, so gate on the
                # reconstructed version's own state too (same rule as the versions endpoint).
                # Index rather than .get(): if a refactor ever drops the field from
                # reconstruction, this gate must fail loud, not quietly open.
                if reconstructed_flag_data["has_encrypted_payloads"]:
                    return Response(
                        {"error": ENCRYPTED_HISTORICAL_EVALUATION_UNAVAILABLE},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                evaluation_filters = reconstructed_flag_data.get("filters") or {}

            except VersionNotFound:
                return Response(
                    {"error": f"Feature flag '{feature_flag.key}' did not exist at the specified timestamp."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except VersionHistoryIncomplete:
                return Response(
                    {"error": "Could not reconstruct flag at timestamp due to incomplete history."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except ValueError as e:
                # e.g. "timestamp must be timezone-aware" from version_history.
                logger.warning("Invalid timestamp for flag reconstruction (flag %s): %s", feature_flag.key, e)
                return Response(
                    {"error": "Invalid timestamp."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            except Exception:
                logger.exception("Failed to reconstruct flag at timestamp for flag %s", feature_flag.key)
                return Response(
                    {"error": "Failed to reconstruct flag at specified timestamp."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        # Bucketing hashes the flag key, and soft-deleting a flag linked to an
        # experiment renames its key to "<key>:deleted:<id>". A historical
        # evaluation must run under the original key, or users land in a
        # different hash bucket than they did historically and get a wrong
        # variant. If a live flag has reclaimed the original key, the flags
        # service would match that flag by key and answer with its current
        # state, so refuse instead.
        evaluation_key = feature_flag.key
        if timestamp and feature_flag.deleted:
            original_key = feature_flag.key_without_tombstone()
            if original_key != feature_flag.key:
                if FeatureFlag.objects.filter(team_id=feature_flag.team_id, key=original_key).exists():
                    return Response(
                        {"error": TOMBSTONED_KEY_REUSED_UNAVAILABLE},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                evaluation_key = original_key

        # Evaluate the flag
        try:
            # Get team API token for Rust service
            team_token = self.team.api_token

            # If we reconstructed a historical version, ship the reconstructed
            # field set as the override payload. Building straight from
            # reconstructed_flag_data avoids round-tripping through an in-memory
            # FeatureFlag(...), which would silently substitute model defaults
            # for any field we forgot to copy (bucketing_identifier,
            # evaluation_runtime, ensure_experience_continuity, evaluation_tags,
            # …) and ship those defaults as the historical value.
            override_definitions = None
            if timestamp and reconstructed_flag_data is not None:
                try:
                    # Use allowlist of fields that Rust expects, avoiding the need to track
                    # what _build_response might inject in the future
                    flag_dict: dict[str, Any] = {
                        k: reconstructed_flag_data[k] for k in RUST_FLAG_FIELDS if k in reconstructed_flag_data
                    }
                    flag_dict.update({"id": feature_flag.id, "key": evaluation_key, "team_id": feature_flag.team_id})

                    # Reconstruction succeeded, so find_version_at_timestamp proved the
                    # flag was not deleted at the timestamp. The reconstructed `deleted`
                    # can still be True: a config-v1 bulk delete sets deleted=True
                    # without a version bump and logs empty changes, so the walk-back
                    # never undoes it. The flags service skips deleted flags, so the
                    # override must ship deleted=False.
                    flag_dict["deleted"] = False

                    # Stringify datetime fields for JSON serialization.
                    if flag_dict.get("created_at") and hasattr(flag_dict["created_at"], "isoformat"):
                        flag_dict["created_at"] = flag_dict["created_at"].isoformat()

                    override_definitions = {evaluation_key: flag_dict}
                except Exception as e:
                    logger.exception("Failed to serialize flag for override")
                    capture_exception(e)
                    return Response(
                        {"error": "Failed to prepare historical flag definition for evaluation."},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    )

            internal_token = settings.INTERNAL_REQUEST_TOKEN
            if not internal_token:
                return Response(
                    {"error": "Internal request token not configured"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            rust_response = get_flags_from_service(
                token=team_token,
                distinct_id=evaluation_distinct_id,
                groups=groups,
                detailed_analysis=True,
                person_properties=person_properties,
                only_use_override_person_properties=timestamp is not None,
                flag_keys=[evaluation_key],
                internal_request_token=internal_token,
                override_flags_definitions=override_definitions,
                # A pooled connection that the service closed fails once with a reset, so retry it.
                # The retry also covers a timeout, which doubles the worst-case wait to about 2x the proxy timeout.
                max_retries=1,
            )

            # Extract the flag result from the Rust response
            flags = rust_response.get("flags", {})
            flag_result = flags.get(evaluation_key)

            # Initialize defaults
            condition_index = None
            reason_description = None
            payload = None
            detailed_conditions: list[dict] = []
            result: bool | str = False

            if flag_result is None:
                result = False
                reason = "flag_not_found"
            else:
                # Extract the detailed flag result data
                if isinstance(flag_result, dict):
                    result = flag_result.get("enabled", False)
                    variant = flag_result.get("variant")
                    reason_data = flag_result.get("reason", {})
                    metadata = flag_result.get("metadata", {})

                    # Extract values from the correct nested structures
                    reason = reason_data.get("code", "unknown") if reason_data else "unknown"
                    reason_description = reason_data.get("description") if reason_data else None
                    condition_index = reason_data.get("condition_index") if reason_data else None
                    payload = metadata.get("payload") if metadata else None
                    # A failed per-flag result also comes back without conditions.
                    # Split it by cause: a dependency the definition cannot resolve
                    # is deterministic, so a 400 tells the caller the request itself
                    # cannot succeed. Anything else (timeouts, connection
                    # exhaustion) is transient service trouble, so keep a logged
                    # 5xx that retries and alerting can see.
                    if timestamp and flag_result.get("failed"):
                        if reason.startswith(("dependency_not_found", "dependency_cycle")):
                            return Response(
                                {"error": f"Historical evaluation failed: {reason_description or reason}."},
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                        logger.error(
                            "Historical evaluation failed in the flags service",
                            extra={"flag_key": feature_flag.key, "reason": reason},
                        )
                        return Response(
                            {"error": f"Historical evaluation failed: {reason_description or reason}. Try again."},
                            status=status.HTTP_502_BAD_GATEWAY,
                        )
                    # Extract conditions from flag result (only valid path per Rust FlagDetails contract).
                    # When ``timestamp`` is set, missing conditions almost certainly means Rust
                    # rejected the internal token and silently fell back to current-state
                    # evaluation: returning a 200 with current-state values would silently corrupt
                    # the historical contract this endpoint promises, so fail loudly instead.
                    if "conditions" not in flag_result:
                        if timestamp:
                            logger.error(
                                "Historical evaluation returned no conditions; INTERNAL_REQUEST_TOKEN may be misconfigured",
                                extra={
                                    "flag_key": feature_flag.key,
                                    "response_keys": list(flag_result.keys()),
                                },
                            )
                            return Response(
                                {"error": "Historical evaluation unavailable. Check service configuration."},
                                status=status.HTTP_502_BAD_GATEWAY,
                            )
                        logger.warning(
                            "Missing 'conditions' key in flag evaluation response",
                            extra={"flag_key": feature_flag.key, "response_keys": list(flag_result.keys())},
                        )
                    detailed_conditions = flag_result.get("conditions", [])

                    # If there's a variant, use it as the result
                    if variant is not None:
                        result = variant
                else:
                    # /flags endpoint with v=2 always returns dict, these branches should never fire
                    logger.error(
                        "Unexpected flag_result type in test_evaluation",
                        extra={
                            "flag_key": feature_flag.key,
                            "result_type": type(flag_result).__name__,
                            "result_value": str(flag_result)[:100],
                        },
                    )
                    return Response(
                        {"error": "Unexpected response format from flag evaluation service"},
                        status=status.HTTP_502_BAD_GATEWAY,
                    )

            # Only echo back the bucketing distinct_id when the caller already
            # had it (they sent it in the request). On the person_id path we
            # picked one for them out of the person's set, and surfacing it
            # would let a ``feature_flag:read``-only token enumerate distinct
            # IDs for any UUID — which normally requires ``person:read``.
            response_evaluation_distinct_id = (
                evaluation_distinct_id if distinct_id and distinct_id in distinct_ids else None
            )
            restricted_properties = split_restricted_property_names(
                get_restricted_properties_with_group_type_index_for_team(
                    user=cast(User, request.user) if request.user.is_authenticated else None,
                    team_id=self.team_id,
                )
            )
            response_data = {
                "flag_key": feature_flag.key,
                "result": result,
                "reason": reason,
                "reason_description": reason_description,
                "condition_index": condition_index,
                "payload": payload,
                "person_properties": redact_restricted_properties(
                    _filter_person_properties_for_flag(
                        evaluation_filters, person_properties, flag_key=feature_flag.key
                    ),
                    restricted_properties.person,
                ),
                "evaluation_distinct_id": response_evaluation_distinct_id,
                "conditions": _redact_restricted_actual_values(
                    detailed_conditions, evaluation_filters, restricted_properties
                ),
            }
            if detect_config_format(evaluation_filters).kind == "v2":
                response_data["conditions_unavailable_reason"] = V2_CONDITIONS_UNAVAILABLE_REASON

            response_serializer = FeatureFlagTestEvaluationResponseSerializer(data=response_data)
            if not response_serializer.is_valid():
                logger.error(
                    "Flag evaluation service response failed validation in test_evaluation",
                    extra={**log_context, "flag_key": feature_flag.key, "errors": response_serializer.errors},
                )
                capture_exception(serializers.ValidationError(response_serializer.errors))
                return Response(
                    {"error": "Unexpected response format from flag evaluation service"},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            return Response(response_serializer.data)

        except RETRYABLE_FLAGS_SERVICE_EXCEPTIONS as e:
            logger.warning(
                "Flag evaluation service unreachable for flag %s: %s", feature_flag.key, e, extra=log_context
            )
            return Response(
                {"error": "Flag evaluation service temporarily unavailable. Please retry."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except requests.exceptions.HTTPError as e:
            service_status = e.response.status_code if e.response is not None else None
            if service_status in (
                status.HTTP_429_TOO_MANY_REQUESTS,
                status.HTTP_503_SERVICE_UNAVAILABLE,
                status.HTTP_504_GATEWAY_TIMEOUT,
            ):
                # The service sends these statuses when it is overloaded or a dependency is down.
                # They clear on retry like a connection error, so they are not captured as exceptions.
                logger.warning(
                    "Flag evaluation service busy for flag %s: HTTP %s",
                    feature_flag.key,
                    service_status,
                    extra=log_context,
                )
                return Response(
                    {"error": "Flag evaluation service temporarily unavailable. Please retry."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            # Django builds the request body and the request serializer validates the user input,
            # so any other error status, a 400 included, is a fault on our side or in the service.
            logger.exception(
                "Flag evaluation service returned an error for flag %s", feature_flag.key, extra=log_context
            )
            capture_exception(e)
            return Response(
                {"error": f"Flag evaluation service returned HTTP {service_status}. Please retry."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except requests.exceptions.JSONDecodeError as e:
            logger.exception(
                "Flag evaluation service returned a body that is not JSON for flag %s",
                feature_flag.key,
                extra=log_context,
            )
            capture_exception(e)
            return Response(
                {"error": "Unexpected response format from flag evaluation service"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except requests.exceptions.RequestException as e:
            logger.warning(
                "Flag evaluation service call failed for flag %s: %s", feature_flag.key, e, extra=log_context
            )
            capture_exception(e)
            return Response(
                {"error": "Flag evaluation service temporarily unavailable. Please retry."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as e:
            logger.exception(
                "Error evaluating flag '%s' for distinct_id='%s' person_id='%s' timestamp='%s': %s",
                feature_flag.key,
                distinct_id,
                person_id,
                timestamp,
                e,
                extra={
                    "team_id": self.team_id,
                    "feature_flag_id": feature_flag.id,
                    "flag_key": feature_flag.key,
                    "distinct_id": distinct_id,
                    "person_id": person_id,
                    "timestamp": timestamp,
                    "groups": groups,
                },
            )
            capture_exception(e)
            return Response({"error": "Failed to evaluate flag"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(
        methods=["GET"],
        detail=True,
        required_scopes=["feature_flag:read"],
        authentication_classes=[
            ProjectSecretAPIKeyAuthentication,
        ],
        throttle_classes=[RemoteConfigThrottle, RemoteConfigProjectSecretApiKeyTeamThrottle],
    )
    @ip_restrictions_exempt_for_secret_keys
    def remote_config(self, request: request.Request, **kwargs):
        response = self._remote_config_response(request, **kwargs)
        # Temporary (Rust remote_config port, phase 2): shadow-compare against Rust; delete after cutover.
        # Guarded here too so a bug in the throwaway shadow can never break the live endpoint.
        try:
            shadow_compare_remote_config(request, response, project_id=self.project_id, key=kwargs["pk"])
        except Exception:
            logger.exception("remote_config shadow comparison failed")
        return response

    def _remote_config_response(self, request: request.Request, **kwargs) -> Response:
        is_flag_id_provided = kwargs["pk"].isdigit()

        try:
            feature_flag = (
                FeatureFlag.objects.get(pk=kwargs["pk"], team__project_id=self.project_id)
                if is_flag_id_provided
                else FeatureFlag.objects.get(key=kwargs["pk"], team__project_id=self.project_id)
            )
        except FeatureFlag.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)

        # The direct lookup skips get_object(), so the per-flag access check has to run here.
        self.check_object_permissions(request, feature_flag)

        if not feature_flag.is_remote_configuration:
            return Response(status=status.HTTP_404_NOT_FOUND)

        # Remote config usage is tracked for telemetry only (never billed), and only genuine SDK
        # fetches (feature-flag-scoped PSAK, phs_…) count. Session and personal-key requests are
        # the app's own preview/decrypt feature, not customer usage,
        # and a session-authenticated GET would otherwise let a cross-site request inflate the team's
        # usage numbers.
        should_count = is_service_auth(request)

        if not feature_flag.active or not feature_flag.has_encrypted_payloads:
            if should_count:
                increment_request_count(self.team.pk, 1, FlagRequestType.REMOTE_CONFIG)
            # A disabled flag evaluates as off in local evaluation and /flags, so it serves no payload here either.
            if not feature_flag.active:
                return _JSONNullResponse()
            return Response(feature_flag.filters.get("payloads", {}).get("true") or None)

        # The object permission check above makes sure the caller can read this flag.
        # get_decrypted_flag_payloads_protected also checks the authentication method,
        # because endpoints without that check use it too.
        try:
            decrypted_flag_payloads = get_decrypted_flag_payloads_protected(
                request, feature_flag.filters.get("payloads", {})
            )
        except InvalidToken as e:
            # The stored ciphertext can't be decrypted by any key in FLAGS_SECRET_KEYS (e.g. it
            # predates a key rotation and was never re-encrypted). Surface a typed JSON error
            # instead of letting the exception become an unhandled 500 with an HTML body, which
            # SDKs can't parse as JSON. The body mirrors the drf-exceptions-hog envelope the Rust
            # feature-flags service returns for this same failure, so the phase-2 shadow-compare
            # (shadow_compare_remote_config) sees identical bodies on both paths.
            logger.exception(
                "Failed to decrypt remote config payload",
                extra={"team_id": self.team_id, "feature_flag_id": feature_flag.id},
            )
            capture_exception(e)
            return Response(
                {
                    "type": "server_error",
                    "code": "remote_config_decrypt_failed",
                    "detail": "Failed to decrypt the remote config payload. Please contact support if the problem persists.",
                    "attr": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Count after a successful decryption so a decrypt failure (500) is never counted.
        if should_count:
            increment_request_count(self.team.pk, 1, FlagRequestType.REMOTE_CONFIG)

        return Response(decrypted_flag_payloads["true"] or None)

    @validated_request(
        query_serializer=ActivityQuerySerializer,
        responses={
            200: OpenApiResponse(response=ActivityLogPaginatedResponseSerializer),
            404: OpenApiResponse(response=None),
        },
    )
    @action(methods=["GET"], detail=True, required_scopes=["activity_log:read"])
    def activity(self, request: request.Request, **kwargs):
        limit = request.validated_query_data["limit"]
        page = request.validated_query_data["page"]

        item = self.get_object()

        activity_page = load_activity(
            scope="FeatureFlag",
            team_id=self.team_id,
            item_ids=[str(item.id)],
            limit=limit,
            page=page,
        )
        return activity_page_response(activity_page, limit, page, request)


class LegacyFeatureFlagViewSet(FeatureFlagViewSet):
    param_derived_from_user_current_team = "project_id"


class CanEditFeatureFlag(BasePermission):
    """
    Permission class to check if a user can edit a specific feature flag.
    This leverages PostHog's existing access control system for feature flags.
    """

    def has_object_permission(self, request, view, obj):
        from products.access_control.backend.facade.user_access_control import UserAccessControl

        # Get the team from the object (feature flag)
        team = obj.team if hasattr(obj, "team") else obj

        # Get user access control for this team
        user_access_control = UserAccessControl(user=request.user, team=team)

        # Check if user has editor or higher access to feature flags for this team
        return user_access_control.check_access_level_for_object(obj, "editor")
