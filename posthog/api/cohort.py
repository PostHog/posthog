import io
import re
import csv
import json
import time
import uuid
import hashlib
import collections
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from functools import partial
from typing import Annotated, Any, ClassVar, Literal, NoReturn, Optional, Union, cast

from django.conf import settings
from django.db import transaction
from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

import requests
import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field, extend_schema_view
from prometheus_client import Counter, Histogram
from pydantic import (
    BaseModel,
    Field,
    ValidationError as PydanticValidationError,
    model_validator,
)
from rest_framework import request, serializers, status, viewsets
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework_csv import renderers as csvrenderers

from posthog.schema import ActorsQuery, HogQLQuery, ProductKey

from posthog.hogql import ast
from posthog.hogql.compiler.bytecode import create_bytecode
from posthog.hogql.constants import CSV_EXPORT_LIMIT, FEATURE_FLAG_PROPERTY_PREFIX, LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.schema.flag_evaluations import FLAG_EVALUATIONS_COMPLETE_DAYS
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.printer import prepare_ast_for_printing
from posthog.hogql.property import PERSON_METADATA_FIELDS, property_to_expr
from posthog.hogql.restricted_properties import PERSON_PROPERTY_CONTAINERS, restricted_feature_flag_names
from posthog.hogql.visitor import TraversingVisitor

from posthog.api.fields import LengthFirstListField
from posthog.api.forbid_destroy_model import ForbidDestroyModel
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.services.flags_service import (
    FlagVersionConflictError,
    PropertyMatchingVersionConflictError,
    batch_evaluate_flag_for_team,
)
from posthog.api.shared import SearchMatchTypeSerializerMixin, SerializedPersonActorSerializer, UserBasicSerializer
from posthog.api.utils import action, paging_params, parse_actor_property_filters, require_query_read_for_hogql_filters
from posthog.clickhouse.events_json import UNPARSEABLE_PROPERTIES_KEY
from posthog.clickhouse.query_tagging import Feature, tag_queries
from posthog.constants import AUTOCAPTURE_EVENT
from posthog.dataclasses import frozen
from posthog.event_usage import report_user_action
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.trigram_search import (
    MAX_SEARCH_LENGTH,
    NAME_FIELD,
    apply_trigram_search,
    drop_similar_when_exact_exists,
    normalize_search_term,
)
from posthog.hogql_queries.actors_query_runner import ActorsQueryRunner
from posthog.hogql_queries.hogql_cohort_query import (
    FLAG_CALL_READS_COMPILE_ERRORS,
    FlagCallReads,
    HogQLCohortQuery,
    batch_flag_call_reads,
    behavioral_date_range,
)
from posthog.hogql_queries.query_runner import ExecutionMode, get_query_runner
from posthog.hogql_queries.serialized_actors import get_serialized_people
from posthog.metrics import LABEL_TEAM_ID
from posthog.models import User
from posthog.models.activity_logging.activity_log import (
    Change,
    Detail,
    dict_changes_between,
    load_activity,
    log_activity,
)
from posthog.models.activity_logging.activity_page import (
    ActivityLogPaginatedResponseSerializer,
    ActivityQueryParamsSerializer,
    activity_page_response,
    parse_activity_page_params,
)
from posthog.models.async_deletion import AsyncDeletion, DeletionType
from posthog.models.flag_evaluations.sql import FLAG_EVALUATIONS_RETENTION_DAYS, FLAG_EVALUATIONS_SOURCE_EVENT
from posthog.models.person.util import get_person_by_uuid, validate_person_uuids_exist
from posthog.models.property.parse import PROPERTY_PARSE_ERRORS, expand_cohort_properties, parse_property_group_data
from posthog.models.property.property import (
    BEHAVIORAL_VALUE_ALIASES,
    SEMVER_OPERATORS,
    STRING_PREFIX_SUFFIX_OPERATORS,
    BehavioralPropertyType,
    Property,
)
from posthog.models.property.relative_date import determine_parsed_date_for_property_matching
from posthog.models.team.team import DEPRECATED_ATTRS, Team
from posthog.models.utils import UUIDT
from posthog.permissions import get_authenticator_scopes, request_subject
from posthog.personhog_client.caller_tag import personhog_caller_tag
from posthog.ph_client import feature_enabled_or_false
from posthog.renderers import SafeJSONRenderer
from posthog.scopes.checks import scopes_not_covered
from posthog.storage.team_metadata_cache import load_cached_flag_settings
from posthog.taxonomy.hidden_events import EVENTS_HIDDEN_IN_QUERY_BUILDERS, HIDDEN_EVENT_REASON
from posthog.utils import format_query_params_absolute_url, safe_int, str_to_bool

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    property_key_overlaps_restriction,
    split_restricted_property_names,
)
from products.access_control.backend.facade.contracts import RestrictedPropertyNames
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.actions.backend.facade.api import get_actions
from products.actions.backend.facade.contracts import ActionStep
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.cdp.backend.filters import build_behavioral_event_expr
from products.cohorts.backend.cohort_enablement import (
    RealtimeLimitReached,
    RealtimeTurnOnRefused,
    backfill_refusal,
    flag_calls_table_refusal,
    prepare_again,
    refuse_edit_over_plan_limits,
    turn_realtime_off,
    turn_realtime_on,
    turn_realtime_on_for_included_cohorts,
)
from products.cohorts.backend.facade.api import get_dynamic_cohort_criteria, legacy_groups_criteria
from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
from products.cohorts.backend.models.cohort import (
    COHORT_REALTIME_SWITCH_FIELDS,
    COHORT_RECALCULATION_FIELDS,
    DEFAULT_COHORT_INSERT_BATCH_SIZE,
    PENDING_POPULATION_CLEARED,
    REALTIME_COHORT_MAX_PERSON_COUNT,
    STATIC_POPULATION_RUN_FIELDS,
    Cohort,
    CohortOrEmpty,
    CohortPopulationMode,
    CohortType,
    Group,
)
from products.cohorts.backend.models.dependencies import (
    extract_cohort_dependencies,
    get_flag_excluded_behavioral_cohort_ids,
)
from products.cohorts.backend.models.leaf_shape import FilterShapeHashes
from products.cohorts.backend.models.util import (
    QUORUM_LOCK_RETRY_AFTER_SECONDS,
    CohortErrorCode,
    StaticCohortQuorumLocked,
    close_open_population_attempts,
    cohort_filters_have_values,
    get_all_cohort_dependencies,
    get_friendly_error_message,
    is_static_cohort_replace_enabled,
    legacy_groups_to_filters,
    population_timestamp_now,
    validate_actors_query_for_cohort,
)
from products.cohorts.backend.models.validation import CohortTypeValidationSerializer
from products.cohorts.backend.parity.eligibility import behavioral_history_over_limit, structural_exclusion
from products.cohorts.backend.parity.tzdates import day_of_instant, resolve_zoneinfo
from products.cohorts.backend.realtime_state import (
    CohortHistoryBuildPhase,
    CohortRealtimeReadiness,
    CohortRealtimeState,
    CohortRealtimeUnavailableReason,
    cohorts_with_realtime_state,
    has_event_criteria,
    realtime_unavailable_reason,
    resolve_realtime_readiness,
)
from products.experiments.backend.facade.cohorts import experiments_using_cohort
from products.experiments.backend.facade.contracts import ExperimentCohortReference
from products.feature_flags.backend.facade.config import ConfigFormatError, UnsupportedConfig, decode_config
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.facade.flags import get_flag_evaluations_read_config
from products.feature_flags.backend.facade.references import references
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.realtime_targeting import is_realtime_cohort_flag_targeting_enabled
from products.product_analytics.backend.facade.models import Insight
from products.surveys.backend.models import Survey
from products.workflows.backend.facade.api import (
    filter_hog_flow_references_by_access_level,
    get_active_workflows_using_realtime_cohort,
    team_has_active_workflows_using_cohorts,
)
from products.workflows.backend.facade.contracts import CohortDependentWorkflow, HogFlowReference


def _workflows_relying_on_cohort(cohort: Cohort) -> list[CohortDependentWorkflow]:
    # Most teams have no active cohort workflows, so skip loading every cohort in the project for them.
    if not team_has_active_workflows_using_cohorts(team_id=cohort.team_id):
        return []
    # A cohort that includes this one as a criterion reads its membership, so a workflow on that cohort
    # also relies on this one. Load the project's cohort references in one query and walk them in memory.
    dependents: defaultdict[int, set[int]] = defaultdict(set)
    for other in Cohort.objects.filter(team__project_id=cohort.team.project_id, deleted=False).only(
        "id", "filters", "groups", "deleted"
    ):
        for dependency_id in extract_cohort_dependencies(other):
            dependents[dependency_id].add(other.id)
    cohort_ids = {cohort.id}
    pending = [cohort.id]
    while pending:
        for dependent_id in dependents[pending.pop()] - cohort_ids:
            cohort_ids.add(dependent_id)
            pending.append(dependent_id)
    return get_active_workflows_using_realtime_cohort(team_id=cohort.team_id, cohort_ids=cohort_ids)


def _token_can_read(request: Request, scope_object: str) -> bool:
    scopes = get_authenticator_scopes(request.successful_authenticator)
    return scopes is None or "*" in scopes or not scopes_not_covered(scopes, [f"{scope_object}:read"])


def _visible_workflows(
    request: Request,
    user_access_control: Optional[UserAccessControl],
    team_id: int,
    workflows: list[CohortDependentWorkflow],
) -> list[CohortDependentWorkflow]:
    # The caller sees the workflows it can view. Callers count every workflow.
    if user_access_control is None or not _token_can_read(request, "hog_flow"):
        return []
    references = [
        HogFlowReference(id=workflow.id, name=workflow.name, status=workflow.status) for workflow in workflows
    ]
    visible_ids = {
        reference.id
        for reference in filter_hog_flow_references_by_access_level(
            team_id, {"blocking": references}, Subject(user_id=user_access_control.user.pk)
        ).get("blocking", [])
    }
    return [workflow for workflow in workflows if workflow.id in visible_ids]


def _visible_flags(
    request: Request,
    user_access_control: Optional[UserAccessControl],
    flags: list[FeatureFlag],
) -> list[FeatureFlag]:
    # The access control loads the access rows of its own team only, so it can't tell whether the caller
    # may view a flag of another environment in the project. Such a flag is counted and not named.
    team = user_access_control.team if user_access_control is not None else None
    if user_access_control is None or team is None or not _token_can_read(request, "feature_flag"):
        return []
    visible_ids = set(
        user_access_control.filter_queryset_by_access_level(
            FeatureFlag.objects.filter(team_id=team.id, id__in=[flag.id for flag in flags]),
            include_all_if_admin=True,
        ).values_list("id", flat=True)
    )
    return [flag for flag in flags if flag.id in visible_ids]


def _names_suffix(visible_names: list[str], total: int) -> str:
    if not visible_names:
        return ""
    hidden = total - len(visible_names)
    return f": {', '.join(visible_names)}" + (f" and {hidden} more" if hidden else "")


def _workflow_names_suffix(
    request: Request,
    user_access_control: Optional[UserAccessControl],
    team_id: int,
    workflows: list[CohortDependentWorkflow],
) -> str:
    visible = _visible_workflows(request, user_access_control, team_id, workflows)
    return _names_suffix([workflow.name for workflow in visible], len(workflows))


def _flag_names_suffix(
    request: Request,
    user_access_control: Optional[UserAccessControl],
    flags: list[FeatureFlag],
) -> str:
    visible = _visible_flags(request, user_access_control, flags)
    return _names_suffix([flag.name or flag.key for flag in visible], len(flags))


def _visible_experiments(
    request: Request,
    user_access_control: Optional[UserAccessControl],
    experiments: tuple[ExperimentCohortReference, ...],
) -> list[ExperimentCohortReference]:
    # The check below reads the access rules of the experiment, but not whether the caller may open the environment
    # of the experiment. So, as with flags, an experiment of another environment in the project is counted and not
    # named.
    team = user_access_control.team if user_access_control is not None else None
    experiments = tuple(experiment for experiment in experiments if team is not None and experiment.team_id == team.id)
    if not experiments or not _token_can_read(request, "experiment"):
        return []
    subject = request_subject(request)
    viewable = authorization.check(
        [
            CheckRequest(
                resource=Resource(
                    type=ResourceType.EXPERIMENT,
                    id=str(experiment.id),
                    project_id=experiment.team_id,
                    created_by_id=experiment.created_by_id,
                ),
                action=Action.VIEW,
                subject=subject,
            )
            for experiment in experiments
        ]
    )
    return [experiment for experiment, ok in zip(experiments, viewable, strict=True) if ok]


def _experiments_block(
    request: Request, user_access_control: Optional[UserAccessControl], cohort: Cohort
) -> dict[str, Any]:
    experiments = experiments_using_cohort(project_id=cohort.team.project_id, cohort_id=cohort.id)
    visible = _visible_experiments(request, user_access_control, experiments)
    page = [
        {"id": experiment.id, "name": experiment.name or "Unnamed"} for experiment in visible[:COHORT_USED_IN_PAGE_SIZE]
    ]
    return {**_used_in_block(page, len(visible)), "hidden": len(experiments) - len(visible)}


COHORT_USED_BY_WORKFLOWS_ERROR_CODE = "cohort_used_by_workflows"
REALTIME_LIMIT_REACHED_ERROR_CODE = "realtime_limit_reached"
REALTIME_CRITERIA_UNSUPPORTED_ERROR_CODE = "realtime_criteria_unsupported"
REALTIME_CRITERIA_UNSUPPORTED_MESSAGE = (
    "Real-time is on for this cohort, and PostHog can't prepare one of its criteria in real time. "
    "Change that criterion, or turn real-time off first."
)


class CohortPersonsResponseSerializer(serializers.Serializer):
    results = SerializedPersonActorSerializer(many=True)
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)


def validate_filters_and_compute_realtime_support(
    filters_dict: dict,
    team: Team,
    current_cohort_type: str | None = None,
    cohort_count: int | None = None,
    apply_history_limit: bool = True,
) -> tuple[dict, str | None, list[str] | None]:
    try:
        if not filters_dict:
            return filters_dict, current_cohort_type, None

        # Defensive check: ensure properties exists and has required structure
        if "properties" not in filters_dict:
            error_msg = "Cohort filter missing properties key"
            logger.warning(error_msg)
            return filters_dict, current_cohort_type, [error_msg]

        properties = filters_dict["properties"]
        if not isinstance(properties, dict):
            error_msg = "Cohort filter properties is not a dict"
            logger.warning(error_msg)
            return filters_dict, current_cohort_type, [error_msg]

        # Check if properties is empty or missing required fields
        if not properties or ("type" not in properties and "values" not in properties):
            error_msg = "Cohort filter properties missing type or values"
            logger.warning(error_msg)
            return filters_dict, current_cohort_type, [error_msg]

        validated_filters = CohortFilters.model_validate(
            {"properties": properties, "filterTestAccounts": filters_dict.get("filterTestAccounts")},
            context={"team": team},
        )

        clean_filters = validated_filters.model_dump(exclude_none=True)

        cohort_type = (
            CohortType.REALTIME
            if _calculate_realtime_support(cast(CohortFilterGroup, validated_filters.properties))
            else None
        )

        if (
            apply_history_limit
            and cohort_type == CohortType.REALTIME
            and behavioral_history_over_limit(
                clean_filters["properties"],
                limit_days=settings.REALTIME_COHORT_MAX_HISTORY_DAYS,
                today=day_of_instant(timezone.now(), resolve_zoneinfo(team.timezone)),
            )
        ):
            cohort_type = None

        # Check if cohort exceeds the maximum person count for real-time evaluation
        if cohort_type == CohortType.REALTIME and cohort_count is not None:
            if cohort_count > REALTIME_COHORT_MAX_PERSON_COUNT:
                cohort_type = None

        # Realtime evaluation compiles bytecode from the cohort's own leaf filters and can't see the
        # test account filters injected at calculation time, so force the batch path for these cohorts.
        if clean_filters.get("filterTestAccounts"):
            cohort_type = None

        return clean_filters, cohort_type, None

    except Exception as e:
        logger.warning(f"Failed to validate cohort filters: {e}")
        return filters_dict, current_cohort_type, [str(e)]


@frozen
class CohortFilterBytecodeResult:
    bytecode: list[Any] | None = None
    error: str | None = None
    condition_hash: str | None = None


# The compiler checks calls against the Python Hog library, which differs from the evaluator's Rust one here.
_ONLY_IN_REALTIME_EVALUATOR = frozenset({"tryBase64Decode"})
_MISSING_FROM_REALTIME_EVALUATOR = frozenset({"print", "run", "sleep"})


class _CalledFunctionNames(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.names: set[str] = set()

    def visit_call(self, node: ast.Call):
        self.names.add(node.name)
        super().visit_call(node)


def _compile_cohort_leaf(expr: ast.Expr, team: Team) -> CohortFilterBytecodeResult:
    context = HogQLContext(team_id=team.id)
    bytecode = create_bytecode(
        expr,
        supported_functions=set(_ONLY_IN_REALTIME_EVALUATOR),
        context=context,
        cohort_membership_supported=True,
        null_safe_comparisons=True,
    ).bytecode
    called = _CalledFunctionNames()
    called.visit(expr)
    for name in sorted(called.names & _MISSING_FROM_REALTIME_EVALUATOR):
        context.add_error(message=f"Hog function `{name}` is not implemented")
    if context.errors:
        # The realtime evaluator scores a call to a function it lacks as a non-match, with no error.
        messages = "; ".join(error.message for error in context.errors if error.message)
        return CohortFilterBytecodeResult(error=messages or "Bytecode compilation failed")
    condition_hash = (
        hashlib.sha256(json.dumps(bytecode, sort_keys=True).encode()).hexdigest()[:16] if bytecode else None
    )
    return CohortFilterBytecodeResult(bytecode=bytecode, condition_hash=condition_hash)


def generate_cohort_filter_bytecode(filter_data: dict, team: Team) -> CohortFilterBytecodeResult:
    """
    Generate HogQL bytecode for cohort filter data.
    Similar to generate_template_bytecode in validation.py but for cohort-specific filters.
    Returns a CohortFilterBytecodeResult with bytecode, error, and condition_hash.
    """
    try:
        # Only treat behavioral as event matcher + optional event properties; unsupported values return None
        if filter_data.get("type") == "behavioral":
            expr = build_behavioral_event_expr(filter_data, team)
            # Unsupported behavioral filters return None → skip bytecode
            if expr is None:
                return CohortFilterBytecodeResult(error="Unsupported behavioral filter for realtime bytecode")
            return _compile_cohort_leaf(expr, team)

        # Check if it's a cohort filter referencing another cohort
        if filter_data.get("type") == "cohort":
            cohort_id = filter_data.get("value")
            if cohort_id is None:
                # If cohort_id is missing, don't generate bytecode
                return CohortFilterBytecodeResult()
            # Type narrowing: cohort_id is not None at this point, and should be int
            try:
                cohort_id_int = int(cohort_id)
            except (ValueError, TypeError):
                return CohortFilterBytecodeResult()
            try:
                referenced_cohort = Cohort.objects.get(team__project_id=team.project_id, id=cohort_id_int)
                # Check if the referenced cohort is realtime
                if referenced_cohort.cohort_type != CohortType.REALTIME:
                    # Don't generate bytecode for non-realtime cohort references
                    return CohortFilterBytecodeResult()
            except Cohort.DoesNotExist:
                # If cohort doesn't exist, don't generate bytecode
                return CohortFilterBytecodeResult()

        property_obj = Property(**filter_data)
        return _compile_cohort_leaf(property_to_expr(property_obj, team), team)
    except Exception as e:
        logger.warning(f"Failed to generate bytecode for cohort filter: {e}")
        return CohortFilterBytecodeResult(error=str(e))


class FilterBytecodeMixin(BaseModel):
    bytecode: list[Any] | None = None
    bytecode_error: str | None = None
    conditionHash: str | None = None

    @model_validator(mode="after")
    def _generate_bytecode(self, info):
        """Generate bytecode for the filter if team context is available."""
        if info and info.context:
            team = info.context.get("team")
            if team:
                result = generate_cohort_filter_bytecode(self.model_dump(exclude_none=True), team)
                if result.error:
                    self.bytecode = None
                    self.conditionHash = None
                    self.bytecode_error = result.error
                elif result.bytecode:
                    self.bytecode = result.bytecode
                    self.conditionHash = result.condition_hash
                    self.bytecode_error = None
        return self


class EventPropFilter(BaseModel, extra="forbid"):
    type: Literal["event", "element"]
    key: str
    value: Any
    operator: str | None = None


class HogQLFilter(BaseModel, extra="forbid"):
    type: Literal["hogql"]
    key: str
    value: Any | None = None


class BehavioralFilter(FilterBytecodeMixin, BaseModel, extra="forbid"):
    type: Literal["behavioral"]
    key: Union[str, int]  # action IDs can be ints
    value: str
    event_type: str
    time_value: int | None = None
    time_interval: str | None = None
    negation: bool = False
    operator: str | None = None
    operator_value: int | None = None
    seq_time_interval: str | None = None
    seq_time_value: int | None = None
    seq_event: Union[str, int] | None = None  # Allow both string and int for seq_event
    seq_event_type: str | None = None
    total_periods: int | None = None
    min_periods: int | None = None
    event_filters: list[Union[EventPropFilter, HogQLFilter]] | None = None
    explicit_datetime: str | None = None
    explicit_datetime_to: str | None = None


class CohortFilter(FilterBytecodeMixin, BaseModel, extra="forbid"):
    type: Literal["cohort"]
    key: Literal["id"]
    value: int
    negation: bool = False


# Date operators that require date value validation
# Note: is_date_exact is not yet supported (see posthog/models/property/util.py)
# Keep in sync with OperatorType in posthog/models/property/property.py
DATE_OPERATORS = ("is_date_after", "is_date_before")

# Operators that compare against exactly one value. A multi-value list is meaningful for
# `icontains`/`not_icontains` in HogQL, which turns it into multiSearchAnyCaseInsensitive, so
# only the single-element case is unwrapped here.
SINGLE_VALUE_OPERATORS = (
    "icontains",
    "not_icontains",
    *STRING_PREFIX_SUFFIX_OPERATORS,
    *DATE_OPERATORS,
    *SEMVER_OPERATORS,
)

# Filter variants that inherit PersonValueValidationMixin, and so store an unwrapped value.
SINGLE_VALUE_FILTER_TYPES = ("person", "person_metadata")


def _single_value_operator_value(operator: str | None, value: Any) -> Any:
    """Unwrap `["x"]` to `"x"` for operators that compare against one string.

    The two cohort readers disagree about a single-element list. HogQL unwraps it
    (posthog/hogql/property.py), so the cohort lists the person, while the Rust flag evaluator
    stringifies it and searches for the literal text `["x"]`, so the flag never matches. Storing
    the unwrapped string is what both readers already agree on.
    """
    if operator in SINGLE_VALUE_OPERATORS and isinstance(value, list) and len(value) == 1:
        # Unwrapping `[None]` gives `None`, which the missing-value check below rejects. That
        # payload saves today, so leave a non-string element wrapped.
        if isinstance(value[0], str):
            return value[0]
    return value


_COMPUTED_FILTER_KEYS = frozenset({"bytecode", "bytecode_error", "conditionHash"})
# The property types that name another cohort.
COHORT_FILTER_TYPES = frozenset({"cohort", "static-cohort", "precalculated-cohort", "dynamic-cohort"})
_FALSE_MEANS_ABSENT_KEYS = frozenset({"negation", "filterTestAccounts"})
# Behavioral types whose window behavioral_date_range reads, where explicit_datetime replaces time_value and time_interval.
_WINDOWED_BEHAVIORAL_VALUES = frozenset(
    {"performed_event", "performed_event_first_time", "performed_event_multiple", "performed_event_sequence"}
)
# A minute window has no entry, because batch calculation and realtime read "m" differently.
_EXPLICIT_DATETIME_UNITS = {"hour": "h", "day": "d", "week": "w", "month": "m", "year": "y"}


def _canonical_criteria(node: Any) -> Any:
    """The criteria with server-computed keys and false flags removed, and single-child groups collapsed.

    The editor wraps conditions in an extra group and the server recompiles bytecode on every save,
    so comparing raw filters would count a save that touched no criteria as a change. The validator
    adds `negation: false` to every criterion, and a criterion without the key means the same thing.
    The editor drops `filterTestAccounts` when it loads a cohort, so a rename sends no key where the
    stored filters can hold `false`.
    """
    if isinstance(node, list):
        return [_canonical_criteria(item) for item in node]
    if not isinstance(node, dict):
        return node
    # A criterion's value is a literal, so a key inside it is part of the criteria even when it shares a computed key's name.
    canonical = {
        key: value if key == "value" else _canonical_criteria(value)
        for key, value in node.items()
        if key not in _COMPUTED_FILTER_KEYS and not (key in _FALSE_MEANS_ABSENT_KEYS and value is False)
    }
    # Legacy rows store a cohort reference's ID as a string. Validation turns an incoming one into an integer.
    if (
        canonical.get("type") in COHORT_FILTER_TYPES
        and isinstance(value := canonical.get("value"), str)
        and value.isdigit()
    ):
        canonical["value"] = int(value)
    # The editor adds the explicit_datetime that a behavioral criterion's time_value and time_interval already imply.
    time_value, time_interval = canonical.get("time_value"), canonical.get("time_interval")
    unit = _EXPLICIT_DATETIME_UNITS.get(time_interval) if isinstance(time_interval, str) else None
    if (
        canonical.get("type") == "behavioral"
        and BEHAVIORAL_VALUE_ALIASES.get(str(canonical.get("value")), canonical.get("value"))
        in _WINDOWED_BEHAVIORAL_VALUES
        and "explicit_datetime_to" not in canonical
        and time_value
        and unit is not None
        and canonical.get("explicit_datetime") == f"-{time_value}{unit}"
    ):
        del canonical["explicit_datetime"]
    values = canonical.get("values")
    # A group with one child matches what the child matches, whatever the group's operator.
    if canonical.get("type") in ("AND", "OR") and isinstance(values, list) and len(values) == 1:
        return values[0]
    return canonical


def _criteria_key(filters: Any) -> str:
    # JSON keeps 1 and 1.0 apart, which Python equality does not, and they compile to different criteria.
    return json.dumps(_canonical_criteria(filters), sort_keys=True, default=str)


def _same_criteria(incoming: Any, stored: Any) -> bool:
    """Whether saving `incoming` over the stored filters leaves the criteria unchanged."""
    return _criteria_key(incoming) == _criteria_key(_coerce_stored_filter_values(stored))


def _criteria_edit_queues_behavioral_run(cohort: Cohort, previous_filters: Any) -> bool:
    """Whether saving the cohort's edited filters queues a behavioral backfill.

    `Cohort._maintain_filter_shape_hashes` decides this on save. It compares against the stored behavioral hash
    when there is one, and against the old filters otherwise. A change against either one counts here. When the
    two disagree, the caller's check still runs.
    """
    previous = FilterShapeHashes.from_filters(previous_filters)
    current = FilterShapeHashes.from_filters(cohort.filters)
    stored_behavioral = cohort.behavioral_filters_shape_hash
    return (
        current.behavioral != previous.behavioral
        or (stored_behavioral is not None and current.behavioral != stored_behavioral)
        or "behavioral" in current.composition_repair_kinds(previous, cohort.filters)
        or (structural_exclusion(previous_filters) is not None and structural_exclusion(cohort.filters) is None)
    )


def _coerce_stored_filter_values(filters: Any) -> Any:
    """Apply the single-value unwrap to a stored filters dict, without re-running validation.

    `update()` compares the incoming filters against the stored ones to decide whether the
    criteria changed. Incoming filters have already been unwrapped by `validate_filters`, so a row
    written before the unwrap existed would compare unequal on a save that touched no criteria,
    and a static cohort holding such a value would become uneditable.
    """
    if isinstance(filters, list):
        return [_coerce_stored_filter_values(item) for item in filters]
    if not isinstance(filters, dict):
        return filters

    coerced = {
        key: _coerce_stored_filter_values(value) if key in ("properties", "values") else value
        for key, value in filters.items()
    }
    # An is_set/is_not_set filter stores no value key, and validate_filters serializes with
    # exclude_none, so writing `value: None` here would make an unchanged filter compare unequal.
    if coerced.get("type") in SINGLE_VALUE_FILTER_TYPES and "value" in coerced:
        coerced["value"] = _single_value_operator_value(coerced.get("operator"), coerced.get("value"))
    return coerced


def _save_keeps_realtime_criteria(cohort: Cohort, filters: Any, will_be_static: bool) -> bool:
    """Whether a save resends the stored criteria of a realtime cohort that stays dynamic.

    `update()` keeps the stored definition of such a cohort instead of recompiling it, so its leaf hashes, its
    readiness stamps and its realtime type stay as they are, and the history limit and the size cap that the
    recompile applies are not checked again. The flag lock lets these saves through for that reason only. Both
    read this function, because a save the lock admits and `update()` recompiles could clear the stamps that a
    flag needs. Pass the cohort as stored, before the save changes it.
    """
    return (
        cohort.cohort_type == CohortType.REALTIME
        and not cohort.is_static
        and not will_be_static
        and _same_criteria(filters, cohort.filters)
    )


class PersonValueValidationMixin(BaseModel):
    """Shared value/operator presence and date-value validation for the person and
    person_metadata filter variants. `_filter_noun` names the variant in error messages."""

    _filter_noun: ClassVar[str]

    operator: str | None = None  # accept any legacy operator
    value: Any | None = None  # mostly likely it's list[str], str, or None

    @model_validator(mode="after")
    def _coerce_single_value_list(self) -> "PersonValueValidationMixin":
        # Runs before the date check below so that check sees the unwrapped value.
        self.value = _single_value_operator_value(self.operator, self.value)
        return self

    @model_validator(mode="after")
    def _missing_keys_check(self):
        missing: list[str] = []

        # value is required unless operator is an *is_set* variant
        if self.value is None and self.operator not in ("is_set", "is_not_set"):
            missing.append("value")

        # operator is required whenever value is supplied,
        # and also when both value & operator are missing
        if self.operator is None:
            missing.append("operator")

        if missing:
            raise ValueError(f"Missing required keys for {self._filter_noun} filter: {', '.join(missing)}")

        return self

    @model_validator(mode="after")
    def _validate_date_value(self):
        if self.operator in DATE_OPERATORS and self.value is not None:
            parsed_date = determine_parsed_date_for_property_matching(self.value)
            if not parsed_date:
                raise ValueError(
                    f"Invalid date value '{self.value}' for operator '{self.operator}'. "
                    f"Expected a relative date (e.g., '-7d', '30d') or an ISO 8601 date (e.g., '2024-01-15')."
                )

        return self


class PersonFilter(FilterBytecodeMixin, PersonValueValidationMixin, extra="forbid"):
    _filter_noun: ClassVar[str] = "person"

    type: Literal["person"]
    key: str
    negation: bool = False


class PersonMetadataFilter(FilterBytecodeMixin, PersonValueValidationMixin, extra="forbid"):
    """Filter on a top-level persons-table column (e.g. created_at) rather than the
    properties JSON. The matching key must be one of PERSON_METADATA_FIELDS."""

    _filter_noun: ClassVar[str] = "person_metadata"

    type: Literal["person_metadata"]
    key: str
    negation: bool = False

    @model_validator(mode="after")
    def _validate_key(self):
        if self.key not in PERSON_METADATA_FIELDS:
            allowed = ", ".join(sorted(PERSON_METADATA_FIELDS))
            raise ValueError(f"Unsupported person_metadata key '{self.key}'. Allowed keys: {allowed}.")
        return self


PropertyFilter = Annotated[
    Union[BehavioralFilter, CohortFilter, PersonFilter, PersonMetadataFilter],
    Field(discriminator="type"),
]

FilterOrGroup = Annotated[Union[PropertyFilter, "CohortFilterGroup"], Field(discriminator="type")]


class CohortFilterGroup(BaseModel, extra="forbid"):
    """AND/OR group containing cohort filters. Named to avoid collision with analytics Group model."""

    type: Literal["AND", "OR"]
    values: list[FilterOrGroup]


CohortFilterGroup.model_rebuild()


def _calculate_realtime_support(group: CohortFilterGroup) -> bool:
    """Check if all filters in the group have valid bytecode to determine realtime support."""
    for value in group.values:
        if hasattr(value, "values"):  # It's another group
            if not _calculate_realtime_support(cast(CohortFilterGroup, value)):
                return False
        else:  # It's a filter
            # person_metadata reads top-level persons-table columns, which the realtime
            # evaluator's person scope doesn't expose (it carries only person.id and
            # person.properties). Any cohort referencing one must use the standard
            # (non-realtime) calculation path, so force the whole cohort non-realtime as
            # soon as a person_metadata filter appears in any group.
            if getattr(value, "type", None) == "person_metadata":
                return False
            # Check if filter has FilterBytecodeMixin and valid bytecode
            if hasattr(value, "bytecode") and hasattr(value, "bytecode_error"):
                if value.bytecode is None or value.bytecode_error is not None:
                    return False
            else:
                # Filter doesn't support bytecode generation
                return False
    return True


class CohortFilters(BaseModel, extra="forbid"):
    properties: CohortFilterGroup
    # When true, the team's person-scoped "internal and test account" filters are ANDed
    # into the cohort criteria at calculation time (see hogql_cohort_query.py).
    filterTestAccounts: Optional[bool] = None


API_COHORT_PERSON_BYTES_READ_FROM_POSTGRES_COUNTER = Counter(
    "api_cohort_person_bytes_read_from_postgres",
    "An estimate of how many bytes we've read from postgres to service person cohort endpoint.",
    labelnames=[LABEL_TEAM_ID],
)

logger = structlog.get_logger(__name__)


class StaticCohortReplacingUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "static_cohort_replacing"
    default_detail = (
        "This cohort is being replaced. Try again shortly. "
        "Members from earlier batches in this request may already be added."
    )
    wait = QUORUM_LOCK_RETRY_AFTER_SECONDS


class AddPersonsToStaticCohortRequestSerializer(serializers.Serializer):
    person_ids = LengthFirstListField(
        child=serializers.UUIDField(
            error_messages={
                "invalid": "Must be a person UUID (the `id` column of the persons table), not a distinct ID or an email."
            }
        ),
        required=True,
        allow_empty=False,
        max_length=DEFAULT_COHORT_INSERT_BATCH_SIZE,
        error_messages={
            "max_length": (
                "Too many person_ids. Send at most {max_length} per request. To add a larger set, set a `query` "
                "on the static cohort instead, and the server adds every matching person."
            )
        },
        help_text=(
            "Person UUIDs to add to the cohort (the `id` column of the persons table, not distinct IDs). "
            f"At most {DEFAULT_COHORT_INSERT_BATCH_SIZE} per request."
        ),
    )


class CohortRealtimeRequestSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(
        help_text="True turns real-time on for the cohort and for every real-time cohort it includes as criteria, and "
        "starts preparing them from past events. PostHog refuses that when the project's plan allows no more cohorts "
        "with real-time on, or when the criteria look back further than the plan allows. True for a cohort that is "
        "already on, and that nothing is preparing, asks PostHog to prepare it again. False turns real-time off. "
        "PostHog refuses that while a feature flag, an active workflow, or another cohort with real-time on reads the "
        "cohort.",
    )


class RemovePersonRequestSerializer(serializers.Serializer):
    person_id = serializers.UUIDField(required=True, help_text="Person UUID to remove from the cohort")


COHORT_USED_IN_PAGE_SIZE = 100


class CohortUsedInFlagSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Feature flag database ID")
    key = serializers.CharField(help_text="Feature flag key (URL slug)")
    name = serializers.CharField(allow_null=True, allow_blank=True, help_text="Feature flag display name")
    archived = serializers.BooleanField(
        help_text="True when the flag is archived. Every flag that is not archived prevents the cohort from being deleted, enabled or not"
    )


class CohortUsedInEnvironmentSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Environment (team) database ID")
    name = serializers.CharField(help_text="Environment display name")


class CohortUsedInInsightSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Insight database ID")
    short_id = serializers.CharField(help_text="Insight short ID used for routing in the frontend")
    name = serializers.CharField(
        help_text="Insight display name; falls back to derived name, then to 'Unnamed' when both are empty"
    )


class CohortUsedInCohortSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Cohort database ID")
    name = serializers.CharField(help_text="Cohort display name; falls back to 'Unnamed' when empty")


class CohortUsedInWorkflowSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Workflow ID (UUID)")
    name = serializers.CharField(allow_blank=True, help_text="Workflow display name")
    status = serializers.CharField(
        help_text="Workflow status. Always 'active', because only active workflows rely on the cohort"
    )


class CohortUsedInExperimentSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="Experiment database ID")
    name = serializers.CharField(help_text="Experiment display name; falls back to 'Unnamed' when empty")


class CohortUsedInFlagsBlockSerializer(serializers.Serializer):
    results = CohortUsedInFlagSerializer(
        many=True, help_text=f"Feature flags referencing this cohort, capped at {COHORT_USED_IN_PAGE_SIZE} results"
    )
    total = serializers.IntegerField(
        help_text="Total number of feature flags referencing this cohort that the caller can view, before truncation"
    )
    hidden = serializers.IntegerField(
        help_text="Number of flags that are not archived and that the caller cannot view. They prevent the cohort from being deleted but never appear in results or total"
    )
    has_more = serializers.BooleanField(help_text="True when more feature flags exist beyond the truncation cap")


class CohortUsedInInsightsBlockSerializer(serializers.Serializer):
    results = CohortUsedInInsightSerializer(
        many=True, help_text=f"Insights referencing this cohort, capped at {COHORT_USED_IN_PAGE_SIZE} results"
    )
    total = serializers.IntegerField(
        help_text="Total number of insights referencing this cohort that the caller can view, before truncation"
    )
    hidden = serializers.IntegerField(
        help_text="Number of insights referencing this cohort that the caller cannot view. They prevent the cohort from being deleted but never appear in results or total"
    )
    has_more = serializers.BooleanField(help_text="True when more insights exist beyond the truncation cap")


class CohortUsedInCohortsBlockSerializer(serializers.Serializer):
    results = CohortUsedInCohortSerializer(
        many=True,
        help_text=f"Cohorts that include this cohort as a criterion, capped at {COHORT_USED_IN_PAGE_SIZE} results",
    )
    total = serializers.IntegerField(
        help_text="Total number of cohorts referencing this cohort that the caller can view, before truncation"
    )
    hidden = serializers.IntegerField(
        help_text="Number of cohorts referencing this cohort that the caller cannot view. They prevent the cohort from being deleted but never appear in results or total"
    )
    has_more = serializers.BooleanField(help_text="True when more cohorts exist beyond the truncation cap")


class CohortUsedInEnvironmentsBlockSerializer(serializers.Serializer):
    results = CohortUsedInEnvironmentSerializer(
        many=True,
        help_text=f"Environments that use this cohort in 'Filter out internal and test users', capped at {COHORT_USED_IN_PAGE_SIZE} results",
    )
    total = serializers.IntegerField(
        help_text="Total number of environments using this cohort in their test account filters, before truncation"
    )
    has_more = serializers.BooleanField(help_text="True when more environments exist beyond the truncation cap")


class CohortUsedInWorkflowsBlockSerializer(serializers.Serializer):
    results = CohortUsedInWorkflowSerializer(
        many=True,
        help_text=(
            f"Active workflows relying on this cohort that the caller can view, capped at {COHORT_USED_IN_PAGE_SIZE} results"
        ),
    )
    total = serializers.IntegerField(
        help_text="Total number of active workflows relying on this cohort, including ones the caller cannot view"
    )
    hidden = serializers.IntegerField(
        help_text="Number of relying workflows the caller cannot view. They count toward total but are never listed"
    )
    has_more = serializers.BooleanField(help_text="True when some relying workflows are not listed in results")


class CohortUsedInExperimentsBlockSerializer(serializers.Serializer):
    results = CohortUsedInExperimentSerializer(
        many=True,
        help_text=f"Experiments that filter on this cohort and that the caller can view, capped at {COHORT_USED_IN_PAGE_SIZE} results",
    )
    total = serializers.IntegerField(
        help_text="Total number of experiments filtering on this cohort that the caller can view, before truncation"
    )
    hidden = serializers.IntegerField(
        help_text="Number of experiments filtering on this cohort that the caller cannot view. They prevent the cohort from being deleted but never appear in results or total"
    )
    has_more = serializers.BooleanField(help_text="True when more experiments exist beyond the truncation cap")


class CohortUsedInResponseSerializer(serializers.Serializer):
    feature_flags = CohortUsedInFlagsBlockSerializer(
        help_text="Feature flags (active and inactive, excluding soft-deleted) that reference this cohort in their targeting conditions, with truncation metadata",
    )
    insights = CohortUsedInInsightsBlockSerializer(
        help_text="Insights referencing this cohort with truncation metadata"
    )
    cohorts = CohortUsedInCohortsBlockSerializer(
        help_text="Other cohorts that include this cohort as a criterion, with truncation metadata"
    )
    test_account_filters = CohortUsedInEnvironmentsBlockSerializer(
        help_text="Environments across the project that use this cohort in 'Filter out internal and test users', with truncation metadata"
    )
    workflows = CohortUsedInWorkflowsBlockSerializer(
        help_text=(
            "Active workflows that trigger on this cohort or branch on its membership. While any exist, the "
            "cohort cannot be deleted or edited in a way that stops it updating in real time."
        )
    )
    experiments = CohortUsedInExperimentsBlockSerializer(
        help_text=(
            "Experiments that are not archived or deleted and whose exposure criteria, metrics or linked shared "
            "metrics filter on this cohort. While any exist, the cohort cannot be deleted."
        )
    )


# Each run carries its per-query stats, so a page stays bounded well above the UI page size of 100.
COHORT_CALCULATION_HISTORY_MAX_LIMIT = 500


class CohortCalculationHistoryQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=COHORT_CALCULATION_HISTORY_MAX_LIMIT,
        help_text=f"Number of calculation runs to return. Defaults to 100, at most {COHORT_CALCULATION_HISTORY_MAX_LIMIT}.",
    )
    offset = serializers.IntegerField(
        required=False, default=0, min_value=0, help_text="Number of calculation runs to skip. Defaults to 0."
    )


class CohortCalculationQuerySerializer(serializers.Serializer):
    query = serializers.CharField(required=False, help_text="Text of the query.")
    query_id = serializers.CharField(required=False, help_text="ClickHouse query ID.")
    query_ms = serializers.IntegerField(required=False, help_text="Query duration in milliseconds.")
    memory_mb = serializers.IntegerField(required=False, help_text="Peak memory the query used, in megabytes.")
    read_rows = serializers.IntegerField(required=False, help_text="Rows the query read.")
    written_rows = serializers.IntegerField(required=False, help_text="Rows the query wrote.")


@extend_schema_field(CohortCalculationQuerySerializer(many=True, allow_null=True))
class CohortCalculationQueriesField(serializers.JSONField):
    pass


class CohortCalculationHistorySerializer(serializers.ModelSerializer):
    queries = CohortCalculationQueriesField(
        read_only=True,
        allow_null=True,
        help_text="Queries the calculation ran, in order. Each entry only has the keys that were recorded.",
    )
    duration_seconds = serializers.ReadOnlyField()
    is_completed = serializers.ReadOnlyField()
    is_successful = serializers.ReadOnlyField()
    total_query_ms = serializers.ReadOnlyField()
    total_memory_mb = serializers.ReadOnlyField()
    total_read_rows = serializers.ReadOnlyField()
    total_written_rows = serializers.ReadOnlyField()
    main_query = serializers.ReadOnlyField()
    mode = serializers.ChoiceField(
        choices=CohortPopulationMode.choices,
        read_only=True,
        allow_null=True,
        help_text="How this static calculation ran: append added matches to existing members, and replace also pruned non-matches. Null for dynamic cohorts or runs that recorded no mode.",
    )

    class Meta:
        model = CohortCalculationHistory
        fields = [
            "id",
            "filters",
            "count",
            "started_at",
            "finished_at",
            "queries",
            "error",
            "duration_seconds",
            "is_completed",
            "is_successful",
            "total_query_ms",
            "total_memory_mb",
            "total_read_rows",
            "total_written_rows",
            "main_query",
            "mode",
        ]
        read_only_fields = fields


class CohortCalculationHistoryResponseSerializer(serializers.Serializer):
    results = CohortCalculationHistorySerializer(many=True, help_text="Calculation runs on this page, newest first.")
    count = serializers.IntegerField(help_text="Number of calculation runs recorded for the cohort.")
    next = serializers.CharField(
        allow_null=True, help_text="Query string for the next page, such as `?limit=100&offset=100`, or null."
    )
    previous = serializers.CharField(
        allow_null=True, help_text="Query string for the previous page, or null on the first page."
    )


class CSVConfig:
    """Configuration constants for CSV processing"""

    # These must be lowercase with no whitespace. Matching compares them to normalize_header() output.
    PERSON_ID_HEADERS = ["person_id", "person-id", "person.id"]
    DISTINCT_ID_HEADERS = ["distinct_id", "distinct-id"]
    EMAIL_HEADERS = ["email", "e-mail"]
    # utf-8-sig strips the byte order mark that Excel and Google Sheets glue onto the first header
    ENCODING = "utf-8-sig"

    @staticmethod
    def normalize_header(header: str) -> str:
        # PostHog exports have written the person column as both "Person.id" and "Person .id". Dropping all whitespace lets both spellings match.
        return "".join(header.split()).lower()

    class ErrorMessages:
        EMPTY_FILE = "CSV file is empty. Please upload a CSV file with at least one row of data."
        MISSING_ID_COLUMN = "Multi-column CSV must contain at least one column with a supported ID header: 'person_id', 'Person.id' (PostHog export format), 'distinct_id', 'distinct-id', or 'email'. Found columns: {columns}"
        NO_VALID_IDS = "CSV file contains no valid person IDs, distinct IDs, or email addresses. Please ensure your file has data rows with person IDs, distinct IDs, or email addresses."
        ENCODING_ERROR = "CSV file encoding is not supported. Please save your file as UTF-8 and try again."
        FORMAT_ERROR = "CSV file format is invalid. Please check your file format and try again."
        GENERIC_ERROR = "An error occurred while processing your CSV file. Please try again or contact support if the problem persists."
        FILE_TOO_LARGE = "CSV file is larger than the limit of {limit}. Split the file into smaller parts and upload them one at a time."
        TOO_MANY_ROWS = (
            "CSV file has more than {limit} rows. Split the file into smaller parts and upload them one at a time."
        )

    @staticmethod
    def file_too_large_message() -> str:
        limit = settings.COHORT_CSV_UPLOAD_MAX_BYTES
        if limit < 1024 * 1024:
            readable = f"{limit:,} bytes"
        else:
            readable = f"{limit / (1024 * 1024):.1f}".removesuffix(".0") + " MB"
        return CSVConfig.ErrorMessages.FILE_TOO_LARGE.format(limit=readable)

    @staticmethod
    def too_many_rows_message() -> str:
        return CSVConfig.ErrorMessages.TOO_MANY_ROWS.format(limit=f"{settings.COHORT_CSV_UPLOAD_MAX_ROWS:,}")


CsvIdType = Literal["distinct_id", "person_id", "email"]


@frozen
class ParsedCsvIds:
    ids: list[str]
    id_type: CsvIdType
    email_property_key: str | None


@frozen
class _CsvIdColumn:
    index: int
    id_type: CsvIdType
    header: str


@extend_schema_field(CohortFilters)  # type: ignore[arg-type]
class CohortFiltersField(serializers.JSONField):
    """Custom JSONField that exposes proper OpenAPI schema for cohort filters."""

    pass


# Keep in sync with CohortConditionFlags / Cohort.compute_condition_type in
# products/cohorts/backend/models/cohort.py — pydantic can't share that TypedDict directly,
# so a new flag added to one won't raise a type error if the other is missed.
class CohortConditionTypeFlags(BaseModel, extra="forbid"):
    person_properties: bool = Field(description="The filters include a person property or person_metadata condition.")
    behavioral: bool = Field(
        description="The filters include a behavioral condition that is not lifecycle-style "
        "(e.g. performed_event, performed_event_multiple, performed_event_sequence, or their "
        "negations)."
    )
    lifecycle: bool = Field(
        description="The filters include a lifecycle-style behavioral condition (first-seen/regularly/"
        "stopped/restarted performing an event)."
    )
    cohorts: bool = Field(description="The filters include a nested reference to another cohort.")


@extend_schema_field(CohortConditionTypeFlags)  # type: ignore[arg-type]
class CohortConditionTypeField(serializers.JSONField):
    """Custom JSONField that exposes proper OpenAPI schema for condition_type flags."""

    pass


# Carries the page's resolved readiness from the list serializer to each row's `get_realtime`.
REALTIME_READINESS_CONTEXT_KEY = "realtime_readiness"
# Caches the product flag's answer for the request, so a list page evaluates it once.
REALTIME_TARGETING_ENABLED_CONTEXT_KEY = "realtime_targeting_enabled"
# Lets a caller save new criteria on an event hidden in query builders. An experiment's exposure cohort
# sets it, because that cohort counts the same event as the experiment's default exposure.
ALLOW_HIDDEN_EVENT_CRITERIA_CONTEXT_KEY = "allow_hidden_event_criteria"


def _is_empty_filters(filters: object) -> bool:
    if not filters:
        return True
    properties = filters.get("properties") if isinstance(filters, dict) else None
    return isinstance(properties, dict) and isinstance(properties.get("values", []), list)


def _has_unparseable_criterion(data: object) -> bool:
    """Whether `data` holds a criterion that parsing drops.

    parse_property_group_data skips a criterion it can't turn into a Property, but realtime cohorts compile
    the raw criterion, so a check that reads only the parsed criteria would miss what it reads.
    """
    if isinstance(data, list):
        return any(_has_unparseable_criterion(item) for item in data)
    # An empty dict is the empty filter that static cohorts store.
    if not isinstance(data, dict) or not data:
        return False
    if str(data.get("type", "")).upper() in ("AND", "OR") and "values" in data:
        return _has_unparseable_criterion(data["values"])
    try:
        Property(**data)
    except PROPERTY_PARSE_ERRORS:
        return True
    return data.get("type") == "behavioral" and _has_unparseable_criterion(data.get("event_filters"))


def _filters_have_unparseable_criterion(filters: object) -> bool:
    return isinstance(filters, dict) and _has_unparseable_criterion(filters.get("properties"))


def _flat_properties(filters: object) -> list[Property]:
    # A static cohort saved before validate_filters checked the shape of empty filters can store any JSON.
    if not isinstance(filters, dict) or not cohort_filters_have_values(filters):
        return []
    return parse_property_group_data(filters["properties"]).flat


@frozen
class _BehavioralEventReference:
    """An event or action that a behavioral criterion names, in its main step or its sequence step."""

    event_type: str | None
    event: Any
    criterion: Property


def _behavioral_event_references(properties: Iterable[Property]) -> Iterator[_BehavioralEventReference]:
    for prop in properties:
        if prop.type == "behavioral":
            yield _BehavioralEventReference(event_type=prop.event_type, event=prop.key, criterion=prop)
            yield _BehavioralEventReference(event_type=prop.seq_event_type, event=prop.seq_event, criterion=prop)


def _hidden_event_references(properties: Iterable[Property]) -> Iterator[tuple[str, Property]]:
    for reference in _behavioral_event_references(properties):
        if reference.event_type == "events" and reference.event in EVENTS_HIDDEN_IN_QUERY_BUILDERS:
            yield str(reference.event), reference.criterion


# products/cohorts/frontend/criteria/flagCallCriterionProblem.ts copies the type, window and filter rules for the
# cohort move notice. A change to these rules needs the same change there.

# The criterion types whose flag calls the batch calculation reads from flag_evaluations.
_FLAG_CALL_CRITERION_TYPES = frozenset(
    {BehavioralPropertyType.PERFORMED_EVENT, BehavioralPropertyType.PERFORMED_EVENT_MULTIPLE}
)
# flag_evaluations holds every flag call only from UTC midnight FLAG_EVALUATIONS_COMPLETE_DAYS back. The batch
# calculation starts a window at midnight in the team's timezone. That midnight can fall on the previous UTC day. So a
# window of N days reads every flag call in it at every hour only when N + 1 days fit.
_MAX_FLAG_CALL_LOOKBACK_HOURS = (FLAG_EVALUATIONS_COMPLETE_DAYS - 1) * 24
_RELATIVE_DATE_UNIT_MAX_HOURS = {"h": 1, "d": 24, "w": 7 * 24, "m": 31 * 24}
_RELATIVE_DATE_PATTERN = re.compile(r"-(\d+)([hdwm])")

_FLAG_CALL_CRITERION_TYPE_REASON = (
    'Only "Completed event", "Did not complete event" and "Completed an event multiple times" can use this event.'
)
_FLAG_CALL_WINDOW_REASON = (
    f"PostHog keeps this event for {FLAG_EVALUATIONS_RETENTION_DAYS} days, so pick a range relative to today that goes back "
    f'{_MAX_FLAG_CALL_LOOKBACK_HOURS // 24} days or less, such as "Last 30 days".'
)
_FLAG_CALL_KEY_REASON = (
    'Add an event property filter where "Feature flag" equals one or more flag keys, and filter only on event '
    "properties."
)
_FLAG_CALL_COMPILE_REASON = "PostHog can't calculate this criterion. Check its count and its event property filters."
_FLAG_CALL_FILTER_REASON = "Use event property filters on this event instead of a SQL expression."
_FLAG_CALL_SQL_EXPRESSION_REASON = (
    "A SQL expression filter on another criterion in this cohort reads this event in a way PostHog can't "
    "calculate. Change that filter, or filter on event properties instead."
)


def _flag_call_window_fits_retention(prop: Property) -> bool:
    try:
        date_from, _ = behavioral_date_range(prop)
    except ValidationError:
        return False
    match = _RELATIVE_DATE_PATTERN.fullmatch(date_from)
    if match is None:
        return False
    count, unit = match.groups()
    return int(count) * _RELATIVE_DATE_UNIT_MAX_HOURS[unit] <= _MAX_FLAG_CALL_LOOKBACK_HOURS


def _has_hogql_filter(prop: Property) -> bool:
    return bool(prop.event_filters) and any(
        event_filter.type == "hogql" for event_filter in parse_property_group_data(prop.event_filters).flat
    )


def flag_call_criterion_shape_problem(prop: Property) -> str | None:
    """Why a criterion on $feature_flag_called has a type, window or filter that flag_evaluations can't serve, or
    None."""
    if prop.value not in _FLAG_CALL_CRITERION_TYPES:
        return _FLAG_CALL_CRITERION_TYPE_REASON
    if not _flag_call_window_fits_retention(prop):
        return _FLAG_CALL_WINDOW_REASON
    # A SQL expression can read flag calls through a saved view, a function predicate, or a subquery that reads
    # calls from before the window starts. The compile check counts none of these, so the guard refuses the expression.
    if _has_hogql_filter(prop):
        return _FLAG_CALL_FILTER_REASON
    return None


@frozen
class HiddenEventRefusal:
    event: str
    reason: str


def _static_hidden_event_reasons(references: Iterable[tuple[str, Property]]) -> collections.Counter[HiddenEventRefusal]:
    reasons: collections.Counter[HiddenEventRefusal] = collections.Counter()
    for event, prop in references:
        reason = (
            flag_call_criterion_shape_problem(prop) if event == FLAG_EVALUATIONS_SOURCE_EVENT else HIDDEN_EVENT_REASON
        )
        if reason is not None:
            reasons[HiddenEventRefusal(event=event, reason=reason)] += 1
    return reasons


def _flag_call_reads_or_none(criteria: Sequence[Property], team: Team) -> FlagCallReads | None:
    """The batch query's flag-call reads for these criteria, or None when it doesn't compile.

    The batch calculation keeps the flag_evaluations swap only when the whole rewritten query resolves. So one
    criterion that reads a field flag_evaluations lacks sends every flag-call criterion in the cohort to events, and
    the criteria compile together. On an organization whose flag calls are only in flag_evaluations, that criterion
    makes the whole query fail to compile instead.
    """
    # The query reads the same events scans with or without negation. A cohort can't negate every criterion.
    values = [{**prop.to_dict(), "negation": False} for prop in criteria]
    try:
        return batch_flag_call_reads(Cohort(team=team, filters={"properties": {"type": "OR", "values": values}}), team)
    except FLAG_CALL_READS_COMPILE_ERRORS:
        return None
    except Exception as error:
        # A malformed filter value can fail an assert in the HogQL printer. The guard refuses the save, so the API
        # returns 400 instead of 500.
        capture_exception(error, additional_properties={"team_id": team.id})
        return None


def _is_flag_call_criterion(prop: Property) -> bool:
    return any(event == FLAG_EVALUATIONS_SOURCE_EVENT for event, _ in _hidden_event_references([prop]))


def _criteria_that_may_read_flag_calls(properties: Iterable[Property]) -> list[Property]:
    """The criteria whose scans decide the batch query's flag_evaluations swap: criteria on $feature_flag_called, and
    criteria with a SQL expression filter, which can query flag calls in a subquery."""
    return [
        prop
        for prop in properties
        if _is_flag_call_criterion(prop) or (prop.type == "behavioral" and _has_hogql_filter(prop))
    ]


def _another_criterions_sql_expression_blocks_swap(candidates: Sequence[Property], team: Team) -> bool:
    """Whether another criterion's SQL expression filter causes the refusal: the cohort has one, and the flag-call
    criteria compile and read no flag calls from events without it."""
    flag_call_criteria = [prop for prop in candidates if _is_flag_call_criterion(prop)]
    if len(flag_call_criteria) == len(candidates):
        return False
    if not flag_call_criteria:
        return True
    reads = _flag_call_reads_or_none(flag_call_criteria, team)
    return reads is not None and reads.reads_from_events == 0


def _criteria_counts(properties: Iterable[Property]) -> collections.Counter[str]:
    return collections.Counter(_criteria_key(prop.to_dict()) for prop in properties)


def _added_unsupported_hidden_event_reference(
    new_properties: Sequence[Property], existing_properties: Sequence[Property], team: Team
) -> HiddenEventRefusal | None:
    """A reference to a hidden event that a save adds and the batch calculation can't count in full, with the
    reason, or None.

    A save may keep or edit an unsupported reference that the stored cohort already has. Only a count above the
    stored count is an addition. A compile failure that the stored cohort already has is not an addition either.
    """
    new_references = list(_hidden_event_references(new_properties))
    existing_references = list(_hidden_event_references(existing_properties))
    added = _static_hidden_event_reasons(new_references) - _static_hidden_event_reasons(existing_references)
    if added:
        return next(iter(added))

    new_candidates = _criteria_that_may_read_flag_calls(new_properties)
    existing_candidates = _criteria_that_may_read_flag_calls(existing_properties)
    if _criteria_counts(new_candidates) == _criteria_counts(existing_candidates):
        return None
    new_reads = _flag_call_reads_or_none(new_candidates, team)
    if new_reads is not None and new_reads.reads_from_events == 0:
        return None
    existing_reads = _flag_call_reads_or_none(existing_candidates, team) if existing_candidates else None
    if new_reads is None:
        if existing_candidates and existing_reads is None:
            return None
        reason = _FLAG_CALL_COMPILE_REASON
    elif existing_reads is not None and new_reads.reads_from_events <= existing_reads.reads_from_events:
        return None
    else:
        reason = _FLAG_CALL_KEY_REASON
    if _another_criterions_sql_expression_blocks_swap(new_candidates, team):
        reason = _FLAG_CALL_SQL_EXPRESSION_REASON
    return HiddenEventRefusal(event=FLAG_EVALUATIONS_SOURCE_EVENT, reason=reason)


# Filter types whose reads the check can map to property names, or that read no restrictable property.
_CHECKED_FILTER_TYPES = frozenset({"person", "group", "event", "element", "behavioral", "person_metadata"}) | (
    COHORT_FILTER_TYPES
)


def _expanded_properties(properties: Iterable[Property]) -> Iterator[Property]:
    """Each property, followed by the event filters of each behavioral criterion, at any depth."""
    for prop in properties:
        yield prop
        if prop.type == "behavioral" and prop.event_filters:
            yield from _expanded_properties(parse_property_group_data(prop.event_filters).flat)


def _restricted_event_property_names(restricted: RestrictedPropertyNames) -> set[str]:
    # An event's $set and $set_once hold person properties.
    names = set(restricted.event) | {
        f"{container}.{name}" for container in PERSON_PROPERTY_CONTAINERS for name in restricted.person
    }
    # A $groupidentify event's $group_set holds group properties. The key does not name the group type.
    # A restriction on any group type therefore counts.
    names |= {f"$group_set.{name}" for name in restricted.group_property_names(None)}
    # Native event JSON derives $active_feature_flags from the $feature_flags map.
    if "$feature_flags" in restricted.event:
        names.add("$active_feature_flags")
    # An event's $feature_flags map holds the value of each $feature/<key> property under <key>.
    # $active_feature_flags lists the keys of the flags that are on.
    if flags := restricted_feature_flag_names(restricted.event):
        names |= {f"$feature_flags.{flag}" for flag in flags} | {"$active_feature_flags"}
    # Native event JSON stores the raw text of properties it could not parse under this key.
    if restricted.event or restricted.person or restricted.group_property_names(None):
        names.add(UNPARSEABLE_PROPERTIES_KEY)
    return names


def _unreadable_property_keys(properties: Iterable[Property], restricted: RestrictedPropertyNames) -> set[str]:
    """Keys of the person, group, and event property filters in `properties` that a member with `restricted` cannot read."""
    event_names = _restricted_event_property_names(restricted)
    decoded_event_names = event_names | {re.sub("%2e", ".", name, flags=re.IGNORECASE) for name in event_names}
    keys: set[str] = set()
    for prop in _expanded_properties(properties):
        if prop.type == "person":
            names: Collection[str] = restricted.person
        elif prop.type == "group":
            names = restricted.group_property_names(prop.group_type_index)
        elif prop.type == "element":
            # Element filters read the element chain that autocapture events carry, and text also reads $el_text.
            sources = ["$elements_chain", "$elements"] + (["$el_text"] if prop.key in ("text", "$el_text") else [])
            if any(property_key_overlaps_restriction(source, event_names) for source in sources):
                keys.add(str(prop.key))
            continue
        elif prop.type == "event":
            key = str(prop.key)
            # Native event JSON derives each $feature/<key> property from the $feature_flags map.
            if key.startswith(FEATURE_FLAG_PROPERTY_PREFIX) and "$feature_flags" in restricted.event:
                keys.add(key)
                continue
            # Native event JSON spells a dot inside a key as %2E. Both spellings read the same value.
            decoded = re.sub("%2e", ".", key, flags=re.IGNORECASE)
            if any(property_key_overlaps_restriction(spelling, decoded_event_names) for spelling in {key, decoded}):
                keys.add(key)
            continue
        else:
            continue
        if property_key_overlaps_restriction(str(prop.key), names):
            keys.add(str(prop.key))
    return keys


def _reads_unnamed_properties(prop: Property) -> bool:
    # An empty key reads the whole properties object. A $virt_ key compiles to reads of other properties.
    key = str(prop.key)
    return prop.type in ("person", "group", "event") and (key == "" or key.startswith("$virt_"))


def _uses_unchecked_filter(properties: Iterable[Property]) -> bool:
    """Whether `properties` hold a filter that can read any property, such as a SQL expression."""
    return any(
        prop.type not in _CHECKED_FILTER_TYPES or _reads_unnamed_properties(prop)
        for prop in _expanded_properties(properties)
    )


@frozen
class _ReferencedDefinition:
    """A cohort or action that cohort criteria reach, with the criteria it adds."""

    resource: Literal["cohort", "action"]
    pk: int
    name: str | None
    team_id: int
    created_by_id: int | None
    properties: list[Property]
    unparseable: bool = False

    def label(self, *, can_view: bool) -> str:
        kind = self.resource.capitalize()
        return f"{kind} '{self.name}' (ID {self.pk})" if can_view and self.name else f"{kind} with ID {self.pk}"


def _action_step_properties(steps: Iterable[ActionStep]) -> list[Property]:
    step_properties: list[Property] = []
    for step in steps:
        if step.properties:
            step_properties.extend(parse_property_group_data(step.properties).flat)
        # A step's URL condition reads the $current_url event property.
        if step.url:
            step_properties.append(Property(key="$current_url", type="event", value=step.url))
        # On an autocapture step, the element conditions read the element chain, as element filters do.
        # A step for any other event ignores them.
        if step.event == AUTOCAPTURE_EVENT:
            for element_key in ("text", "href", "selector", "tag_name"):
                if (element_value := getattr(step, element_key)) is not None:
                    step_properties.append(Property(key=element_key, type="element", value=element_value))
    return step_properties


def _referenced_criteria(properties: list[Property], team: Team) -> Iterator[_ReferencedDefinition]:
    """Each action and dynamic cohort that `properties` uses, at any depth.

    A cohort's criteria can match actions, and an action's steps can filter on cohorts, so both are walked together.
    """
    checked_cohorts: set[int] = set()
    checked_actions: set[int] = set()
    pending = list(properties)
    while pending:
        # A cohort stored before event filters were validated can name another cohort or an action inside them.
        current, pending = list(_expanded_properties(pending)), []
        cohort_ids = {
            cohort_id
            for prop in current
            if prop.type in COHORT_FILTER_TYPES and (cohort_id := safe_int(prop.value)) is not None
        } - checked_cohorts
        checked_cohorts |= cohort_ids
        # A delete request can carry criteria that include a deleted cohort. The check therefore covers deleted cohorts.
        # A static cohort's members are a stored list. Its criteria never run again.
        for included in get_dynamic_cohort_criteria(project_id=team.project_id, cohort_ids=cohort_ids):
            cohort_properties = parse_property_group_data(included.properties).flat
            pending.extend(cohort_properties)
            yield _ReferencedDefinition(
                resource="cohort",
                pk=included.id,
                name=included.name,
                team_id=included.team_id,
                created_by_id=included.created_by_id,
                properties=cohort_properties,
                unparseable=_filters_have_unparseable_criterion(included.filters),
            )
        action_ids = {
            action_id
            for reference in _behavioral_event_references(current)
            if reference.event_type == "actions" and (action_id := safe_int(reference.event)) is not None
        } - checked_actions
        checked_actions |= action_ids
        if action_ids:
            for matched_action in get_actions(action_ids=action_ids, project_id=team.project_id):
                step_properties = _action_step_properties(matched_action.steps)
                pending.extend(step_properties)
                yield _ReferencedDefinition(
                    resource="action",
                    pk=matched_action.id,
                    name=matched_action.name,
                    team_id=matched_action.team_id,
                    created_by_id=matched_action.created_by_id,
                    properties=step_properties,
                    unparseable=_has_unparseable_criterion([step.properties for step in matched_action.steps]),
                )


def _stored_properties(stored_filters: object) -> list[Property]:
    # Stored criteria only choose the wording of a refusal. Old rows that no longer parse read as empty, so the
    # member still gets the refusal instead of a server error.
    try:
        return _flat_properties(stored_filters)
    except (TypeError, ValueError, KeyError, AttributeError):
        return []


def _own_criteria_refusal(
    candidate: list[Property], stored: list[Property], restricted: RestrictedPropertyNames
) -> str | None:
    own_keys = _unreadable_property_keys(candidate, restricted)
    if own_keys:
        keys = ", ".join(sorted(own_keys))
        if _unreadable_property_keys(stored, restricted):
            return (
                f"This cohort's criteria use properties you don't have access to ({keys}). "
                "Ask someone with access to change its criteria."
            )
        return (
            f"You don't have access to these properties, so cohort criteria can't use them: {keys}. "
            "Remove them, or ask someone with access to add them."
        )
    if _uses_unchecked_filter(candidate):
        if _uses_unchecked_filter(stored):
            return (
                "This cohort's criteria use a filter that can read any property, such as a SQL expression, and some "
                "properties are hidden from you. Ask someone with access to change its criteria."
            )
        return (
            "Some properties are hidden from you, so cohort criteria can't use SQL expression filters or other "
            "filters that can read any property. Remove that filter, or ask someone with access to add it."
        )
    return None


def _referenced_criteria_refusal(
    definition: _ReferencedDefinition,
    restricted: RestrictedPropertyNames,
    user: User,
    can_read_resource: Callable[[str], bool],
    *,
    already_used: Callable[[_ReferencedDefinition], bool] = lambda _definition: False,
) -> str | None:
    keys = _unreadable_property_keys(definition.properties, restricted)
    if not keys and not definition.unparseable and not _uses_unchecked_filter(definition.properties):
        return None
    # The message names the definition and its properties only to a member who can view it.
    can_view = can_read_resource(definition.resource) and authorization.check(
        resource=Resource(
            type=ResourceType(definition.resource),
            id=str(definition.pk),
            project_id=definition.team_id,
            created_by_id=definition.created_by_id,
        ),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    )
    if not can_view:
        what = "a filter you don't have access to"
    elif keys:
        what = f"properties you don't have access to ({', '.join(sorted(keys))})"
    elif definition.unparseable:
        what = "a criterion that can't be checked for hidden properties"
    else:
        what = "a filter that can read any property, such as a SQL expression"
    label = definition.label(can_view=can_view)
    if already_used(definition):
        return f"{label} uses {what}, and this cohort's criteria include it. Ask someone with access to change them."
    return f"{label} uses {what}, so this cohort can't use it. Remove that criterion, or ask someone with access to add it."


def action_steps_refusal(
    steps: Iterable[ActionStep],
    *,
    team: Team,
    user: object,
    can_read_resource: Callable[[str], bool] = lambda _resource: True,
) -> str | None:
    """Why `user` can't save these action steps, or None when they can read every property the steps reach.

    A cohort that matches the action calculates it with no user, so a hidden property in a step would show
    in the cohort's members. The function also refuses unchanged steps, so a caller that allows an unchanged
    resave must skip the call.
    """
    restricted = _restricted_property_names(user, team)
    if restricted is None:
        return None
    steps = list(steps)
    properties = _action_step_properties(steps)
    if keys := _unreadable_property_keys(properties, restricted):
        return (
            f"You don't have access to these properties, so action steps can't use them: {', '.join(sorted(keys))}. "
            "Remove them, or ask someone with access to add them."
        )
    if _uses_unchecked_filter(properties):
        return (
            "Some properties are hidden from you, so action steps can't use SQL expression filters or other "
            "filters that can read any property. Remove that filter, or ask someone with access to add it."
        )
    if _has_unparseable_criterion([step.properties for step in steps]):
        return (
            "Some properties are hidden from you, so action steps can't include a filter that can't be "
            "checked for them. Fix or remove that filter, or ask someone with access to add it."
        )
    for definition in _referenced_criteria(properties, team):
        if refusal := _referenced_criteria_refusal(definition, restricted, cast(User, user), can_read_resource):
            return refusal
    return None


QUERY_COHORT_REFUSAL = (
    "Some properties are hidden from you, so you can't create or restore a cohort built from a query. "
    "Ask someone with access to do it."
)


def restricts_any_property(user: object, team: Team) -> bool:
    """Whether property access control hides any property from `user` in `team`."""
    return _restricted_property_names(user, team) is not None


def _restricted_property_names(user: object, team: Team) -> RestrictedPropertyNames | None:
    """The property names `user` cannot read, or None when nothing is hidden from them."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    restrictions = get_restricted_properties_with_group_type_index_for_team(user=cast(User, user), team_id=team.pk)
    return split_restricted_property_names(restrictions) if restrictions else None


def unreadable_criteria_refusal(
    filters: object,
    *,
    stored_filters: object,
    team: Team,
    user: object,
    can_read_resource: Callable[[str], bool] = lambda _resource: True,
) -> str | None:
    """Why `user` can't save these cohort filters, or None when they can read every property the filters reach.

    The check covers the dynamic cohorts and actions the filters reach, at any depth. `stored_filters` changes only
    the refusal message. The function also refuses unchanged criteria, so a caller that allows an unchanged resave
    must skip the call.
    A refusal names a referenced cohort or action only when `can_read_resource` allows the caller's token to read it.
    """
    restricted = _restricted_property_names(user, team)
    if restricted is None:
        return None
    candidate = _flat_properties(filters)
    stored = _stored_properties(stored_filters)
    if refusal := _own_criteria_refusal(candidate, stored, restricted):
        return refusal
    if _filters_have_unparseable_criterion(filters):
        return (
            "Some properties are hidden from you, so cohort criteria can't include a criterion that can't be "
            "checked for them. Fix or remove that criterion, or ask someone with access to add it."
        )
    stored_references: set[tuple[str, int]] | None = None

    def already_used(definition: _ReferencedDefinition) -> bool:
        nonlocal stored_references
        if stored_references is None:
            stored_references = {(reference.resource, reference.pk) for reference in _referenced_criteria(stored, team)}
        return (definition.resource, definition.pk) in stored_references

    for definition in _referenced_criteria(candidate, team):
        if refusal := _referenced_criteria_refusal(
            definition,
            restricted,
            cast(User, user),
            can_read_resource,
            already_used=already_used,
        ):
            return refusal
    return None


def _team_from_serializer_context(context: dict[str, Any]) -> Optional[Team]:
    """The team, from whichever context shape the caller provided.

    The viewset passes a `get_team` lambda, experiments pass `team`, feature flag copy passes
    `team_id`. Prefer an already-materialized object over the lambda, which can issue a query on
    cold cache.
    """
    team = context.get("team")
    if team is None and context.get("get_team"):
        team = context["get_team"]()
    if team is None and context.get("team_id"):
        team = Team.objects.filter(pk=context["team_id"]).first()
    return team


def _realtime_targeting_enabled(context: dict[str, Any]) -> bool:
    """Whether the request's user is in the realtime cohort flag targeting rollout.

    Every realtime surface sits behind that product flag, and the API is the switch the frontend
    reads, so `realtime` is null for everyone outside it. Cloud evaluates the flag locally in the
    common case, but the helper is allowed to fall back to a remote call, so callers ask only
    about cohorts a realtime state could describe. The answer is cached in the serializer context
    so the list path pays it once per page.
    """
    if REALTIME_TARGETING_ENABLED_CONTEXT_KEY not in context:
        request = context.get("request")
        team = _team_from_serializer_context(context)
        context[REALTIME_TARGETING_ENABLED_CONTEXT_KEY] = (
            request is not None and team is not None and is_realtime_cohort_flag_targeting_enabled(request, team=team)
        )
    return context[REALTIME_TARGETING_ENABLED_CONTEXT_KEY]


def _resolve_realtime_readiness_if_in_rollout(
    cohorts: Sequence[Cohort], context: dict[str, Any]
) -> dict[int, CohortRealtimeReadiness]:
    """Readiness for the cohorts that have one, or an empty map.

    Eligibility is checked before the rollout flag, and not after, so a project the pipeline does
    not cover never pays for a flag evaluation that cannot change its answer.
    """
    relevant = cohorts_with_realtime_state(cohorts)
    if not relevant or not _realtime_targeting_enabled(context):
        return {}
    return resolve_realtime_readiness(relevant)


def _can_edit(user_access_control: Optional[UserAccessControl]) -> Callable[[Cohort], bool]:
    # Turning a cohort on also writes the cohorts it includes, so each one needs the access a direct switch needs.
    return lambda cohort: (
        user_access_control is not None
        and user_access_control.check_access_level_for_object(cohort, required_level="editor")
    )


def _report_realtime_limit_reached(
    request: Request, cohort: Cohort, error: RealtimeLimitReached, source: Literal["switch", "create", "edit"]
) -> None:
    report_user_action(
        cast(User, request.user),
        "cohort realtime limit reached",
        {
            **cohort.get_analytics_metadata(),
            "limit": error.limit,
            "allowed": error.allowed,
            "used": error.used,
            "source": source,
        },
        team=cohort.team,
        request=request,
    )


_REALTIME_EDIT_REFUSAL_REASONS: dict[str, str] = {
    CohortRealtimeUnavailableReason.TEST_ACCOUNT_FILTER: 'Realtime cohorts can\'t apply "Filter out internal and test users".',
    CohortRealtimeUnavailableReason.ACTION_CRITERIA: "One of the criteria is an action, which realtime cohorts can't match on.",
    CohortRealtimeUnavailableReason.UNSUPPORTED_CRITERIA: "One of the criteria can't be matched in realtime.",
    CohortRealtimeUnavailableReason.INCLUDES_NON_REALTIME_COHORT: "The criteria include a cohort that isn't realtime.",
    CohortRealtimeUnavailableReason.HISTORY_OVER_LIMIT: "The criteria look back further than realtime cohorts can.",
}


_BACKFILL_REFUSAL_MESSAGES: dict[CohortRealtimeUnavailableReason | None, str] = {
    CohortRealtimeUnavailableReason.UNSUPPORTED_TIME_RANGE: (
        "Realtime is on for this cohort, and one of its event criteria uses a time range realtime cohorts "
        "don't support. Use a range of whole days back from today, such as the last 7 days, or turn realtime "
        "off first."
    ),
    CohortRealtimeUnavailableReason.NEGATED_CRITERIA: (
        "Realtime is on for this cohort, and some people would match it only through negated criteria, such as "
        '"Did not complete event". Put each negated criterion in a group that matches all criteria and includes one '
        "that isn't negated, or turn realtime off first."
    ),
}


def _backfill_refusal_message(reason: CohortRealtimeUnavailableReason | None) -> str:
    return _BACKFILL_REFUSAL_MESSAGES.get(reason, REALTIME_CRITERIA_UNSUPPORTED_MESSAGE)


def _typed_off_realtime_message(reason: CohortRealtimeUnavailableReason | None) -> str:
    sentence = _REALTIME_EDIT_REFUSAL_REASONS.get(reason) if reason is not None else None
    if sentence is None:
        return (
            "Realtime is on for this cohort, and it can't stay on with this change. "
            "Undo the change, or turn realtime off for this cohort first."
        )
    return (
        f"Realtime is on for this cohort, and it can't stay on with this change. {sentence} "
        "Change that, or turn realtime off for this cohort first."
    )


def _turn_realtime_on_after_save(
    turn_on: Callable[..., list[int]],
    cohort: Cohort,
    request: Request,
    user_access_control: Optional[UserAccessControl],
    source: Literal["create", "edit"],
) -> None:
    """Turn realtime on after a request saved the cohort. A refusal or an error leaves the save in place."""
    try:
        turn_on(cohort.team_id, cohort.pk, can_edit=_can_edit(user_access_control))
    except RealtimeTurnOnRefused as error:
        if isinstance(error, RealtimeLimitReached):
            _report_realtime_limit_reached(request, cohort, error, source)
        logger.info("cohort_realtime_turn_on_after_save_refused", cohort_id=cohort.pk, error=str(error))
        return
    except Exception as error:
        capture_exception(error, additional_properties={"cohort_id": cohort.pk, "team_id": cohort.team_id})
        return
    cohort.refresh_from_db(fields=list(COHORT_REALTIME_SWITCH_FIELDS))


class CohortHistoryBuildSerializer(serializers.Serializer):
    phase = serializers.ChoiceField(
        choices=CohortHistoryBuildPhase.choices,
        help_text="What the build is doing now: `waiting` to start, `scanning` past events, or "
        "`checking` the membership it produced. A build that is queued but has not started reports "
        "`waiting` too.",
    )
    percent_complete = serializers.IntegerField(
        allow_null=True,
        help_text="How much of the event history has been scanned, 0 to 100. Null outside the "
        "`scanning` phase, and while the scan is still being planned.",
    )
    updated_at = serializers.DateTimeField(
        allow_null=True, help_text="When this build last made progress. Null while it is still queued."
    )


class CohortRealtimeReadinessSerializer(serializers.Serializer):
    state = serializers.ChoiceField(
        choices=CohortRealtimeState.choices,
        help_text="Whether feature flags can target this cohort now. `ready`: they can, and they "
        "see membership changes within about a minute. `building` / `rebuilding`: PostHog is "
        "preparing the cohort from past events, and flags cannot target it yet. "
        "`needs_attention`: the cohort qualifies but nothing is preparing it. `off`: the cohort qualifies and "
        "real-time is off for it, so feature flags cannot target it until it is turned on. When `reason` is set, "
        "it can't be turned on, and `reason` says why. `daily`: the cohort can't be real-time, so its membership only comes from the "
        "once-a-day calculation. See `reason`. `person_properties`: it matches on person properties, which flags read "
        "directly, so they can always target it. `static`: it is a fixed list of people.",
    )
    ready_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the cohort became targetable by feature flags. Null unless the state is `ready`.",
    )
    build = CohortHistoryBuildSerializer(
        allow_null=True,
        help_text="The build preparing the cohort. Null unless the state is `building` or `rebuilding`.",
    )
    reason = serializers.ChoiceField(
        choices=CohortRealtimeUnavailableReason.choices,
        allow_null=True,
        help_text="Why feature flags can't target the cohort. On a `daily` cohort, the first of these that keeps it off "
        "real-time: `unsupported_criteria`, one of its criteria can't be matched in real time, such as a sequence of "
        "events or a lifecycle criterion. `action_criteria`, one of its criteria matches on an action. "
        "`includes_non_realtime_cohort`, it includes a cohort that was not real-time when it was last saved. "
        "`history_over_limit`, its criteria look back further than real-time cohorts can. `members_over_limit`, it "
        "matches more people than a real-time cohort can hold. `test_account_filter`, it filters out internal and test "
        "users. On an `off` cohort, the first of these that keeps it from being turned on: `unsupported_time_range`, "
        "one of its event criteria uses a time range real-time cohorts don't support. `negated_criteria`, some people "
        "match it only through negated criteria, such as did not complete an event. `history_over_limit`, its criteria "
        "look back further than the project's plan allows. On a `needs_attention` cohort, why nothing can prepare it: "
        "`too_large_to_build`, the events in its criteria happen too often for PostHog to prepare it automatically. "
        "`unsupported_time_range`, one of its event criteria uses a time range real-time cohorts don't support, so "
        "PostHog can't prepare it. `negated_criteria`, some people match it only through negated criteria, so PostHog "
        "can't prepare it. Null in every other case, including a `daily` cohort whose stored criteria don't "
        "show why.",
    )
    history_limit_days = serializers.IntegerField(
        allow_null=True,
        help_text="The most days real-time cohort criteria can look back on the project's plan. Null unless the reason "
        "is `history_over_limit`.",
    )


class CohortListSerializer(serializers.ListSerializer):
    """Resolves every row's realtime readiness once, instead of once per row.

    Readiness reads backfill rows, so leaving it to the child serializer would put two queries on
    each cohort of a page. This is the only hook DRF gives that sees the whole page.
    """

    def to_representation(self, data: Any) -> Any:
        cohorts = list(data)
        # `child` is only None before `many=True` binds one, which cannot happen during rendering.
        assert self.child is not None
        self.child.context[REALTIME_READINESS_CONTEXT_KEY] = _resolve_realtime_readiness_if_in_rollout(
            cohorts, self.child.context
        )
        return super().to_representation(cohorts)


def _completed_calculations_newest_first(cohort: Any) -> QuerySet[CohortCalculationHistory]:
    return CohortCalculationHistory.objects.filter(cohort=cohort, finished_at__isnull=False).order_by(
        "-started_at", "-id"
    )


def _effective_filters(filters: dict | None, groups: list | None) -> dict | None:
    # Mirrors Cohort.properties precedence: filters win over the legacy groups field, so clearing
    # filters re-activates preserved groups.
    if filters:
        return filters
    return legacy_groups_to_filters(groups) if groups else None


def _referenced_cohort_ids(filters: dict) -> list[Any]:
    return [
        prop.value
        for prop in parse_property_group_data(filters.get("properties")).flat
        if prop.type in ("cohort", "static-cohort", "precalculated-cohort", "dynamic-cohort")
    ]


def _viewable_cohort_ids(cohorts: list[Cohort], subject: Optional[Subject]) -> set[int]:
    if not cohorts:
        return set()
    viewable = authorization.check(
        [
            CheckRequest(
                resource=Resource(
                    type=ResourceType.COHORT,
                    id=str(cohort.pk),
                    project_id=cohort.team_id,
                    created_by_id=cohort.created_by_id,
                ),
                action=Action.VIEW,
                subject=subject,
            )
            for cohort in cohorts
        ]
    )
    return {cohort.pk for cohort, ok in zip(cohorts, viewable, strict=True) if ok}


def cohort_label(cohort: Cohort, viewable: bool) -> str:
    # An error message names a cohort only when the member can view it.
    if viewable and cohort.name:
        return f"'{cohort.name}' (ID {cohort.pk})"
    return f"with id {cohort.pk}"


def _validate_referenced_cohorts(
    team: Team,
    referenced_ids: list[Any],
    subject: Optional[Subject],
    *,
    restoring: bool,
    check_view: bool,
    restored_with_it: frozenset[int] = frozenset(),
) -> None:
    # The lookup includes deleted cohorts so that the error can name the cohort.
    cohorts_by_id = Cohort.objects.filter(team__project_id=team.project_id).in_bulk(
        {cohort_id for cohort_id in map(safe_int, referenced_ids) if cohort_id is not None}
    )
    viewable_ids = _viewable_cohort_ids(list(cohorts_by_id.values()), subject) if check_view else set()
    # A deleted cohort's page has no criteria editor. The restore messages therefore do not ask the user to remove the criterion.
    for value in referenced_ids:
        cohort = cohorts_by_id.get(safe_int(value))
        if cohort is None:
            detail = (
                f"This cohort can't be restored because it includes cohort with id {value}, which does not exist. Create a new cohort instead."
                if restoring
                else f"Cohort with id {value} does not exist. Choose another cohort or remove this criterion."
            )
            raise ValidationError(detail=detail, code="cohort_does_not_exist")
        if check_view and cohort.pk not in viewable_ids:
            detail = (
                f"This cohort can't be restored because it includes cohort with id {cohort.pk}, which you don't have access to."
                if restoring
                else f"You don't have access to cohort with id {cohort.pk}. Choose another cohort or remove this criterion."
            )
            raise ValidationError(detail=detail, code="cohort_access_denied")
        if cohort.deleted and cohort.pk not in restored_with_it:
            # When check_view is set, the loop has already raised for a cohort the subject can't view.
            label = cohort_label(cohort, check_view or bool(_viewable_cohort_ids([cohort], subject)))
            detail = (
                f"This cohort includes cohort {label}, which has been deleted. Restore that cohort first."
                if restoring
                else f"Cohort {label} has been deleted. Choose another cohort or remove this criterion."
            )
            raise ValidationError(detail=detail, code="cohort_does_not_exist")


def validate_cohort_restorable(cohort: Cohort, subject: Optional[Subject], *, restored_with_it: frozenset[int]) -> None:
    """Refuse to restore a cohort whose criteria include a cohort that is missing, deleted, or hidden from the subject.

    Undoing a delete from the project tree restores the cohort without the cohort API, so it calls this.
    It applies the rules that the cohort API applies to a restore.
    A cohort in `restored_with_it` is deleted now but the same undo request restores it, so it does not count as deleted.
    """
    # Static criteria run once, when the cohort is created, so a restore does not calculate them.
    if cohort.is_static:
        return
    filters = _effective_filters(cohort.filters, cohort.groups)
    if not filters:
        return
    _validate_referenced_cohorts(
        cohort.team,
        _referenced_cohort_ids(filters),
        subject,
        restoring=True,
        check_view=True,
        restored_with_it=restored_with_it,
    )


class CohortSerializer(SearchMatchTypeSerializerMixin, serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True)
    _create_in_folder = serializers.CharField(required=False, allow_blank=True, write_only=True)
    _create_static_person_ids = serializers.ListField(
        required=False,
        child=serializers.CharField(),
        write_only=True,
        default=[],
        max_length=DEFAULT_COHORT_INSERT_BATCH_SIZE,
        help_text="Person UUIDs to add to a new static cohort.",
    )

    # Explicit filters field with proper OpenAPI schema
    filters = CohortFiltersField(required=False, allow_null=True)

    # Explicit condition_type field with proper OpenAPI schema
    condition_type = CohortConditionTypeField(
        read_only=True,
        allow_null=True,
        help_text="Flags describing which kinds of conditions the cohort's filters contain. "
        "Null when the cohort has no filters to classify.",
    )

    # If this cohort is an exposure cohort for an experiment
    experiment_set: serializers.PrimaryKeyRelatedField = serializers.PrimaryKeyRelatedField(many=True, read_only=True)  # ty: ignore[invalid-assignment]
    last_error_message = serializers.SerializerMethodField()
    realtime = serializers.SerializerMethodField()
    realtime_enabled = serializers.BooleanField(
        required=False,
        help_text="Whether real-time is on for this cohort, so PostHog keeps its membership current for feature flags "
        "and workflows. Send true when you create a cohort to turn real-time on for it. It stays false when the project "
        "has no real-time cohorts or the cohort's criteria can't be real-time. For an existing cohort, use the `realtime` "
        "endpoint to turn it on or off.",
    )
    population_mode = serializers.ChoiceField(
        choices=CohortPopulationMode.choices,
        write_only=True,
        required=False,
        help_text=(
            "How to populate the static cohort from the query. 'append' adds newly matched persons to existing "
            "members. 'replace' also removes members the query no longer matches. A replace runs in the background. "
            "Read the cohort until 'is_calculating' is false; if the query matched no persons, 'last_error_message' "
            "says the replace was refused and the members are unchanged. Only accepted together with query on an "
            "existing static cohort."
        ),
    )

    class Meta:
        model = Cohort
        list_serializer_class = CohortListSerializer
        fields = [
            "id",
            "name",
            "description",
            "groups",
            "deleted",
            "filters",
            "query",
            "version",
            "pending_version",
            "is_calculating",
            "created_by",
            "created_at",
            "last_calculation",
            "last_backfill_person_properties_at",
            "errors_calculating",
            "last_error_message",
            "count",
            "last_import_total_count",
            "last_import_unmatched_count",
            "is_static",
            "cohort_type",
            "condition_type",
            "realtime",
            "realtime_enabled",
            "experiment_set",
            "search_match_type",
            "_create_in_folder",
            "_create_static_person_ids",
            "population_mode",
        ]
        read_only_fields = [
            "id",
            "version",
            "pending_version",
            "is_calculating",
            "created_by",
            "created_at",
            "last_calculation",
            "last_backfill_person_properties_at",
            "errors_calculating",
            "last_error_message",
            "count",
            "last_import_total_count",
            "last_import_unmatched_count",
            "experiment_set",
            "condition_type",
            "realtime",
        ]
        extra_kwargs = {
            "query": {
                "help_text": (
                    "Query that populates a static cohort, as a HogQLQuery or ActorsQuery. Setting it runs the query "
                    "and adds newly matched persons to the cohort, keeping existing members by default. "
                    "Can't be combined with filters."
                ),
            },
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Basic list payload (opt-in via `?basic=true` on the list endpoint): drop
        # the heavy JSON columns the cohort picker never reads. Keeps the
        # response small for teams with thousands of cohorts. Default output is
        # unchanged; only callers that explicitly ask get the trimmed shape.
        if self.context.get("basic_cohort_list"):
            # Keep `filters`: the feature-flag intent warning reads it off `cohortsById`
            # (see featureFlagIntentWarningLogic.hasBehavioralCriteria) to flag behavioral
            # cohorts that can't be evaluated locally. `last_error_message` is computed from
            # a per-row correlated subquery over CohortCalculationHistory (see
            # safely_get_queryset), and `experiment_set` costs a prefetch — basic-list callers
            # read neither, so drop them and skip the extra queries there. `realtime` stays: the
            # flag picker and the flag condition chip read it off this payload, and it costs no
            # query unless a page holds a realtime cohort whose build is in flight.
            for field_name in ("query", "groups", "last_error_message", "experiment_set"):
                self.fields.pop(field_name, None)

    @extend_schema_field(
        CohortRealtimeReadinessSerializer(
            allow_null=True,
            help_text="Whether feature flags can target this cohort, and the progress of the build "
            "that gets it there. Null outside the real-time cohort flag targeting rollout, on projects "
            "the realtime pipeline does not cover, and for cohorts that match on neither events nor "
            "person properties, which nothing in the flag API decides on.",
        )
    )
    def get_realtime(self, cohort: Cohort) -> Optional[dict[str, Any]]:
        readiness = self.context.get(REALTIME_READINESS_CONTEXT_KEY)
        if readiness is None:
            # A single cohort — create, update, retrieve. The list path fills the context in
            # `CohortListSerializer` so a page costs the same two queries as one row.
            readiness = _resolve_realtime_readiness_if_in_rollout([cohort], self.context)
        state = readiness.get(cohort.pk)
        return CohortRealtimeReadinessSerializer(state).data if state is not None else None

    def get_last_error_message(self, cohort: Cohort) -> Optional[str]:
        # A static cohort is populated once, and nothing re-runs it afterwards, so the messages
        # that promise an automatic retry must not reach one.
        will_retry = not cohort.is_static

        # Prefer the annotated last_error_code when available
        if hasattr(cohort, "last_error_code"):
            if cohort.last_error_code:
                return get_friendly_error_message(cohort.last_error_code, will_retry=will_retry)
            return None

        # Fall back to querying the most recent completed calculation.
        # If a newer completed run succeeded (error is empty/NULL), the cohort has recovered
        # and no stale error from an older failed run should be surfaced.
        # Old records may have error set but error_code=NULL; get_friendly_error_message
        # returns None for those, so they won't surface user-facing messages.
        last_completed_calculation = _completed_calculations_newest_first(cohort).first()
        if last_completed_calculation and last_completed_calculation.error:
            return get_friendly_error_message(last_completed_calculation.error_code, will_retry=will_retry)
        return None

    def validate_realtime_enabled(self, value: bool) -> bool:
        # update() never reads this field, so a changed value would be dropped without an error. The `realtime`
        # action runs the turn-on checks and queues the build. DRF reads a boolean left out of form data as false,
        # so only a value the request sent is compared.
        if (
            self.instance is not None
            and "realtime_enabled" in self.initial_data
            and value != cast(Cohort, self.instance).realtime_enabled
        ):
            raise ValidationError(
                "To turn real-time on or off for an existing cohort, send `enabled` to the cohort's `realtime` endpoint.",
                code="realtime_enabled_read_only",
            )
        return value

    def validate_cohort_type(self, value):
        """Validate that the cohort type matches the filters"""
        if not value:
            return value

        cohort_data = {
            "cohort_type": value,
            "is_static": self.initial_data.get(
                "is_static",
                getattr(self.instance, "is_static", False) if self.instance else False,
            ),
            "query": self.initial_data.get(
                "query",
                getattr(self.instance, "query", None) if self.instance else None,
            ),
            "filters": self.initial_data.get(
                "filters",
                getattr(self.instance, "filters", None) if self.instance else None,
            ),
        }

        type_serializer = CohortTypeValidationSerializer(data=cohort_data, team_id=self.context["team_id"])
        if not type_serializer.is_valid():
            # NB: Get the first error message, since it's the only one we're interested in
            if "cohort_type" in type_serializer.errors:
                raise ValidationError(type_serializer.errors["cohort_type"][0])
            raise ValidationError("Invalid cohort type for the given filters")

        return value

    def _handle_static(
        self,
        cohort: Cohort,
        context: dict,
        validated_data: dict,
        person_ids: list[str] | None,
        parsed_csv: ParsedCsvIds | None,
    ) -> None:
        from posthog.tasks.calculate_cohort import (
            insert_cohort_from_feature_flag,
            insert_cohort_from_filters,
            insert_cohort_from_query,
        )

        if parsed_csv is not None or person_ids:
            if person_ids:
                uuids = validate_person_uuids_exist(self.context["team_id"], person_ids)
                cohort.insert_users_list_by_uuid(uuids, team_id=self.context["team_id"])
            if parsed_csv is not None:
                self._enqueue_csv_ids(parsed_csv, cohort)
        elif context.get("from_feature_flag_key"):
            insert_cohort_from_feature_flag.delay(cohort.pk, context["from_feature_flag_key"], self.context["team_id"])
        elif validated_data.get("query"):
            insert_cohort_from_query.delay(cohort.pk, self.context["team_id"])
        elif cohort_filters_have_values(validated_data.get("filters")):
            insert_cohort_from_filters.delay(cohort.pk, self.context["team_id"])
        elif person_ids is not None:
            # Empty list explicitly provided (e.g. MCP creating an empty static cohort to add persons later)
            cohort.insert_users_list_by_uuid([], team_id=self.context["team_id"])
        else:
            raise ValidationError(
                "Invalid source for static cohort. Requires criteria, a csv, feature flag, existing cohort or query."
            )

    def create(self, validated_data: dict, *args: Any, **kwargs: Any) -> Cohort:
        request = self.context["request"]
        validated_data["created_by"] = request.user

        has_filter_criteria = cohort_filters_have_values(validated_data.get("filters"))
        if not validated_data.get("is_static"):
            validated_data["is_calculating"] = True
        if validated_data.get("query") and has_filter_criteria:
            raise ValidationError("Cannot set both query and filters at the same time.")

        # Process bytecode for filters if present. Static cohorts define
        # membership by an explicit list of person IDs, so their cohort_type
        # must never be overridden by the filter-based realtime calculation.
        if validated_data.get("filters") and not validated_data.get("is_static"):
            team = Team.objects.get(id=self.context["team_id"])
            clean_filters, computed_cohort_type, _ = validate_filters_and_compute_realtime_support(
                validated_data["filters"],
                team,
                current_cohort_type=validated_data.get("cohort_type"),
            )
            validated_data["filters"] = clean_filters
            validated_data["cohort_type"] = computed_cohort_type

        person_ids = validated_data.pop("_create_static_person_ids", None)
        parsed_csv = validated_data.pop("_parsed_csv", None)
        realtime_enabled = validated_data.pop("realtime_enabled", False)
        cohort = Cohort.objects.create(team_id=self.context["team_id"], **validated_data)

        if cohort.is_static:
            if (
                self.context.get("from_cohort_id")
                or self.context.get("from_feature_flag_key")
                or validated_data.get("query")
                or has_filter_criteria
            ):
                cohort.is_calculating = True
                cohort.save(update_fields=["is_calculating"])

            self._handle_static(cohort, self.context, validated_data, person_ids, parsed_csv)
            # Refresh from DB to get updated count field set by _insert_users_list_with_batching
            cohort.refresh_from_db()
        elif cohort.query is not None:
            raise ValidationError("Cannot create a dynamic cohort with a query. Set is_static to true.")
        else:
            cohort.enqueue_calculation(initiating_user=request.user)

        if realtime_enabled and _realtime_targeting_enabled(self.context):
            _turn_realtime_on_after_save(
                partial(turn_realtime_on, notify_user_id=request.user.id),
                cohort,
                request,
                self._user_access_control(),
                "create",
            )

        report_user_action(
            request.user,
            "cohort created",
            cohort.get_analytics_metadata(),
            team=cohort.team,
            request=request,
        )
        return cohort

    def _parse_csv_file(self, file) -> tuple[list[str], Iterator[list[str]]]:
        """Handle file reading and CSV parsing with error handling"""
        # Decodes row by row, so the upload is never held whole in memory as bytes, text, or a list of lines.
        reader = csv.reader(io.TextIOWrapper(file, encoding=CSVConfig.ENCODING, newline=""))

        # Skip empty rows at the beginning
        first_row: list[str] = []
        while not first_row:
            row = next(reader, None)
            if row is None:
                raise ValidationError({"csv": [CSVConfig.ErrorMessages.EMPTY_FILE]})
            first_row = row

        return first_row, reader

    def _is_single_column_format(self, first_row: list) -> bool:
        """Determine if CSV should be treated as single-column format"""
        non_empty_cols = [col for col in first_row if col.strip()]
        return len(non_empty_cols) <= 1

    def _is_person_id_header(self, header: str) -> bool:
        """Check if header indicates person_id column"""
        return CSVConfig.normalize_header(header) in CSVConfig.PERSON_ID_HEADERS

    def _is_email_header(self, header: str) -> bool:
        """Check if header indicates email column"""
        return CSVConfig.normalize_header(header) in CSVConfig.EMAIL_HEADERS

    def _find_id_column(self, headers: list[str]) -> _CsvIdColumn | None:
        """Find the index, type, and actual column name of the ID column in headers, with preference order: person_id > distinct_id > email"""
        normalized_headers = [h.strip() for h in headers]
        header_keys = [CSVConfig.normalize_header(h) for h in headers]

        # First, look for person_id columns (preferred)
        for i, key in enumerate(header_keys):
            if key in CSVConfig.PERSON_ID_HEADERS:
                return _CsvIdColumn(index=i, id_type="person_id", header=normalized_headers[i])

        # Then, look for distinct_id columns
        for i, key in enumerate(header_keys):
            if key in CSVConfig.DISTINCT_ID_HEADERS:
                return _CsvIdColumn(index=i, id_type="distinct_id", header=normalized_headers[i])

        # Finally, look for email columns
        for i, key in enumerate(header_keys):
            if key in CSVConfig.EMAIL_HEADERS:
                return _CsvIdColumn(index=i, id_type="email", header=normalized_headers[i])

        return None

    def _append_id_within_row_limit(self, ids: list[str], id_value: str) -> None:
        if len(ids) >= settings.COHORT_CSV_UPLOAD_MAX_ROWS:
            raise ValidationError({"csv": [CSVConfig.too_many_rows_message()]})
        ids.append(id_value)

    def _extract_ids_single_column(
        self,
        first_row: list[str],
        reader: Iterator[list[str]],
        skip_header: bool = False,
    ) -> list[str]:
        """Process single-column CSV format"""
        distinct_ids: list[str] = []

        # Include first row only if it's not a header
        if not skip_header and first_row and first_row[0].strip() != "":
            self._append_id_within_row_limit(distinct_ids, first_row[0].strip())

        for row in reader:
            if len(row) > 0:
                stripped_id = row[0].strip()
                if stripped_id != "":
                    self._append_id_within_row_limit(distinct_ids, stripped_id)
        return distinct_ids

    def _extract_ids_multi_column(self, reader: Iterator[list[str]], id_col: int) -> list[str]:
        """Process multi-column CSV format with robust error handling"""
        ids: list[str] = []
        skipped_rows = 0

        for row in reader:
            # Skip rows with incorrect number of columns
            if len(row) <= id_col:
                skipped_rows += 1
                continue

            # Extract ID if present and non-empty
            id_value = row[id_col].strip()
            if id_value != "":
                self._append_id_within_row_limit(ids, id_value)

        if skipped_rows > 0:
            logger.info(
                f"Skipped {skipped_rows} rows with incorrect column count in CSV for team {self.context['team_id']}"
            )

        return ids

    def _parse_csv_ids(self, file) -> ParsedCsvIds:
        """Parse the uploaded CSV into IDs, raising a ValidationError on the csv field for any problem"""
        try:
            first_row, reader = self._parse_csv_file(file)

            id_type: CsvIdType
            email_property_key: str | None = None
            if self._is_single_column_format(first_row):
                if first_row and self._is_person_id_header(first_row[0]):
                    ids = self._extract_ids_single_column(first_row, reader, skip_header=True)
                    id_type = "person_id"
                elif first_row and self._is_email_header(first_row[0]):
                    ids = self._extract_ids_single_column(first_row, reader, skip_header=True)
                    id_type = "email"
                    email_property_key = first_row[0].strip()
                else:
                    # Single column format treated as distinct_ids for backwards compatibility
                    ids = self._extract_ids_single_column(first_row, reader, skip_header=False)
                    id_type = "distinct_id"
            else:
                result = self._find_id_column(first_row)

                if result is None:
                    available_headers = [h.strip() for h in first_row if h.strip()]
                    raise ValidationError(
                        {
                            "csv": [
                                CSVConfig.ErrorMessages.MISSING_ID_COLUMN.format(
                                    columns=", ".join(f"'{h}'" for h in available_headers)
                                    if available_headers
                                    else "none"
                                )
                            ]
                        }
                    )

                ids = self._extract_ids_multi_column(reader, result.index)
                id_type = result.id_type
                if id_type == "email":
                    email_property_key = result.header
        except ValidationError:
            raise
        except UnicodeDecodeError as e:
            raise ValidationError({"csv": [CSVConfig.ErrorMessages.ENCODING_ERROR]}) from e
        except Exception as e:
            capture_exception(e, additional_properties=self._csv_error_properties())
            message = (
                CSVConfig.ErrorMessages.FORMAT_ERROR
                if isinstance(e, csv.Error)
                else CSVConfig.ErrorMessages.GENERIC_ERROR
            )
            raise ValidationError({"csv": [message]}) from e

        if not ids:
            raise ValidationError({"csv": [CSVConfig.ErrorMessages.NO_VALID_IDS]})
        return ParsedCsvIds(ids=ids, id_type=id_type, email_property_key=email_property_key)

    def _csv_error_properties(self) -> dict[str, Any]:
        return {
            "cohort_id": self.instance.pk if self.instance is not None else None,
            "team_id": self.context["team_id"],
        }

    def _enqueue_csv_ids(self, parsed: ParsedCsvIds, cohort: Cohort) -> None:
        """Schedule the import of IDs that _parse_csv_ids already validated"""
        from posthog.tasks.calculate_cohort import calculate_cohort_from_list

        # Set calculating flag immediately so UI shows loading state
        cohort.is_calculating = True
        cohort.save(update_fields=["is_calculating"])

        try:
            logger.info(f"Processing CSV upload for cohort {cohort.pk} with {len(parsed.ids)} {parsed.id_type}s")
            # A killed import leaves its history row open. The stuck-cohort sweep resets a cohort whose newest row stays
            # open past its cutoff. That row stays the newest until the task of this upload starts. A run that is still
            # alive overwrites this stamp when it finishes.
            close_open_population_attempts(cohort.pk, finished_at=timezone.now())
            calculate_cohort_from_list.delay(
                cohort.pk,
                parsed.ids,
                team_id=self.context["team_id"],
                id_type=parsed.id_type,
                email_property_key=parsed.email_property_key,
            )
        except Exception as e:
            cohort.is_calculating = False
            cohort.population_claimed_at = None
            cohort.save(update_fields=["is_calculating", "population_claimed_at"])
            capture_exception(e, additional_properties={"cohort_id": cohort.pk, "team_id": self.context["team_id"]})
            raise ValidationError({"csv": [CSVConfig.ErrorMessages.GENERIC_ERROR]}) from e

    def validate_query(self, query: Optional[dict]) -> Optional[dict]:
        if not query:
            return None
        if not isinstance(query, dict):
            raise ValidationError("Query must be a dictionary.")
        if query.get("kind") == "ActorsQuery":
            ActorsQuery.model_validate(query)
            validate_actors_query_for_cohort(query)
        elif query.get("kind") == "HogQLQuery":
            HogQLQuery.model_validate(query)
        else:
            raise ValidationError(f"Query must be an ActorsQuery or HogQLQuery. Got: {query.get('kind')}")
        return query

    def validate_groups(self, groups: Optional[list]) -> Optional[list]:
        # Legacy `groups` payloads are turned into `Group` objects during creation, where a group
        # missing all of properties/action_id/event_id (or carrying unexpected keys) raises a plain
        # exception. Validate here so bad input returns a 400 instead of surfacing as a 500.
        if groups is None:
            return groups
        if not isinstance(groups, list):
            raise ValidationError("Groups must be a list of cohort group definitions.")
        for index, group in enumerate(groups):
            if not isinstance(group, dict):
                raise ValidationError(f"Cohort group at index {index} must be an object.")
            try:
                Group(**group)
            except (ValueError, TypeError) as exc:
                raise ValidationError(f"Invalid cohort group at index {index}: {exc}")
        return groups

    def _cohort_will_be_static(self) -> bool:
        if "is_static" in self.initial_data:
            return str_to_bool(self.initial_data["is_static"])
        return bool(getattr(self.instance, "is_static", False))

    def _reactivates_static_cohort(self, attrs: dict) -> bool:
        instance = cast(Optional[Cohort], self.instance)
        return instance is not None and instance.is_static and attrs.get("is_static") is False

    def _effective_filters_after_update(self, attrs: dict) -> dict | None:
        instance = cast(Optional[Cohort], self.instance)
        return _effective_filters(
            attrs.get("filters", instance.filters if instance else None),
            attrs.get("groups", instance.groups if instance else None),
        )

    def validate_filters(self, raw: dict):
        """
        1. structural/schema check → pydantic
        2. domain rules (feature-flag gotchas) → bespoke fn
        3. bytecode generation → add bytecode fields to filters
        """
        cohort_will_be_static = self._cohort_will_be_static()

        if cohort_will_be_static and not cohort_filters_have_values(raw) and _is_empty_filters(raw):
            return raw
        if not isinstance(raw, dict) or "properties" not in raw:
            raise ValidationError(
                {
                    "detail": "Must contain a 'properties' key with type and values",
                    "type": "validation_error",
                }
            )
        try:
            # Validate structure
            team = self.context.get("get_team", lambda: None)()
            validated = CohortFilters.model_validate(raw, context={"team": team})
            raw = validated.model_dump(exclude_none=True)

        except PydanticValidationError as exc:
            # pydantic → drf error shape
            raise ValidationError(detail=self._cohort_error_message(exc))

        self._validate_feature_flag_constraints(raw, cohort_will_be_static)  # keep your side-rules
        return raw

    def _team_for_warehouse_access_check(self) -> Optional[Team]:
        # Resolved from whichever context shape the caller provided, so the check can't be skipped.
        return _team_from_serializer_context(self.context)

    def _is_static_cohort_replace_enabled(self) -> bool:
        team = _team_from_serializer_context(self.context)
        return team is not None and is_static_cohort_replace_enabled(team)

    def _validate_population_mode(self, attrs: dict) -> None:
        if "population_mode" not in attrs:
            return

        if not self._is_static_cohort_replace_enabled():
            raise ValidationError({"population_mode": ["The static cohort replace option is not enabled."]})

        if self.instance is None:
            raise ValidationError({"population_mode": ["population_mode cannot be specified on create."]})

        is_static = attrs.get("is_static", self.instance.is_static)
        if not is_static:
            raise ValidationError({"population_mode": ["population_mode is only supported on static cohorts."]})

        has_csv = bool(attrs.get("_parsed_csv")) or self.context["request"].FILES.get("csv") is not None
        if has_csv:
            raise ValidationError({"population_mode": ["population_mode cannot be used with CSV uploads."]})

        if not attrs.get("query"):
            # The property-access check drops a resent stored query for a restricted member.
            if "query" not in attrs and self.initial_data.get("query"):
                raise ValidationError(detail=QUERY_COHORT_REFUSAL, code="restricted_property")
            raise ValidationError({"population_mode": ["population_mode requires query in the same request."]})

    def _validate_warehouse_access(self, attrs: dict) -> None:
        """Background execution runs the cohort without warehouse access control (the definition
        is team-owned), so access is enforced here instead: the member saving the definition must
        be able to read every warehouse table it resolves through. Covers every way a definition
        can change - `filters`, the legacy `groups` field, and query-based cohorts' `query`."""
        instance = cast(Optional[Cohort], self.instance)
        # Flipping a static cohort to dynamic activates its preserved definition.
        reactivating_static = self._reactivates_static_cohort(attrs)
        if not reactivating_static and not any(field in attrs for field in ("filters", "groups", "query")):
            return
        team = self._team_for_warehouse_access_check()
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if team is None or user is None or not getattr(user, "is_authenticated", False):
            return
        # Gate on the same flag the enforcement in Database.create_for uses.
        if not feature_enabled_or_false(
            "hogql-warehouse-access-control",
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id)},
            },
            send_feature_flag_events=False,
        ):
            return

        # Check what survives the save, not just the fields in the payload.
        effective = self._effective_filters_after_update(attrs)
        properties = effective.get("properties") if effective else None
        # A payload query is what's being saved; a flip re-activates the instance's preserved query.
        query = attrs["query"] if "query" in attrs else (instance.query if reactivating_static and instance else None)

        try:
            if properties:
                HogQLCohortQuery(
                    property_groups=expand_cohort_properties(parse_property_group_data(properties), team), team=team
                ).get_query_executor(user=user).generate_clickhouse_sql()
            if query:
                context = HogQLContext(team_id=team.pk, team=team, user=user, enable_select_queries=True)
                runner = get_query_runner(query, team=team, limit_context=LimitContext.COHORT_CALCULATION)
                prepare_ast_for_printing(runner.to_query(), context=context, dialect="clickhouse")
        except TableAccessDeniedError as e:
            raise ValidationError(
                f"Can't save this cohort: you don't have access to table `{e.table_name}`, which its definition uses."
            )
        except Exception:
            # Only access denials gate saving; other compile problems surface elsewhere.
            return

    def _validate_cohort_references(self, attrs: dict) -> None:
        """Reject criteria that include a cohort that is deleted, does not exist, or that the caller can't view.

        The flag evaluator loads only non-deleted cohorts. A flag on a cohort that includes a
        deleted one therefore fails on every request. A cohort that includes another cohort lists
        the other cohort's members, so the caller must be able to view every cohort it includes.

        This check covers only this cohort's own references. Each included cohort's own save checks
        its references. A deeper check here would block this save because of a fault in another
        cohort. A caller who can view an included cohort can already list its members, nested
        cohorts included, so the view check also stops at direct references.
        """
        instance = cast(Optional[Cohort], self.instance)
        deleting = instance is not None and bool(attrs.get("deleted"))
        restoring = instance is not None and instance.deleted and attrs.get("deleted") is False
        reactivating = self._reactivates_static_cohort(attrs)
        if not (restoring or reactivating or "filters" in attrs or "groups" in attrs):
            return
        # Static criteria run once, when the cohort is created. The editor resends them on every save.
        # DRF reads an is_static that a form leaves out as false, so a save that makes the cohort dynamic is checked.
        if instance is not None and not reactivating and self._cohort_will_be_static():
            return

        team = _team_from_serializer_context(self.context)
        if team is None:
            return
        effective = self._effective_filters_after_update(attrs)
        if not effective:
            return
        referenced_ids = _referenced_cohort_ids(effective)
        if not referenced_ids:
            return
        # A save that resends the stored criteria adds no reference, so it skips the view check.
        # Restoring a cohort or making a static cohort dynamic starts to calculate the stored
        # criteria. A save of a static cohort skips this check, and stored criteria can predate this
        # check. Both cases therefore get the full check.
        criteria_unchanged = (
            instance is not None
            and not restoring
            and not reactivating
            and _criteria_key(effective) == self._stored_criteria_key()
        )
        # The delete call sends the whole cohort, criteria included. Checking it would block
        # deleting a cohort that includes a deleted cohort. A delete that changes the criteria
        # still saves them, so it gets the full check.
        if deleting and criteria_unchanged:
            return

        _validate_referenced_cohorts(
            team,
            referenced_ids,
            request_subject(self.context["request"]),
            restoring=restoring,
            check_view=not criteria_unchanged,
        )

    def _stored_criteria_key(self) -> str:
        # Incoming criteria pass through validate_filters, which turns a legacy string cohort ID
        # into an int. The stored criteria go through the same model, so that a save that resends
        # them compares equal. No team context is passed, so validation skips the bytecode that the key drops.
        stored = _coerce_stored_filter_values(self._effective_filters_after_update({}))
        try:
            stored = CohortFilters.model_validate(stored).model_dump(exclude_none=True)
        except PydanticValidationError:
            pass
        return _criteria_key(stored)

    def validate(self, attrs: dict) -> dict:
        # Field-level validate_filters only runs when the PATCH body includes `filters`. This
        # object-level guard covers the static-to-dynamic flip when it does not, re-checking the
        # instance's preserved behavioral filters against the feature-flag rule.
        attrs = super().validate(attrs)

        cohort_will_be_static = self._cohort_will_be_static()
        if not attrs.get("filters") and attrs.get("groups") and not cohort_will_be_static:
            derived_filters = legacy_groups_to_filters(attrs["groups"])
            if not derived_filters:
                raise ValidationError(
                    {"groups": "The provided legacy groups could not be converted to cohort filters."}
                )

            # Same schema and feature-flag checks as the `filters` field.
            attrs["filters"] = self.validate_filters(derived_filters)

        parsed_csv = self._parse_csv_upload(attrs)
        if parsed_csv is not None:
            attrs["_parsed_csv"] = parsed_csv
        self._validate_cohort_references(attrs)
        self._validate_readable_properties(attrs)
        self._validate_warehouse_access(attrs)
        self._validate_no_new_hidden_event_criteria(attrs)
        self._validate_population_mode(attrs)

        # Filters win over legacy groups, so once filters are set, store only filters.
        if attrs.get("filters") and attrs.get("groups") and not cohort_will_be_static:
            attrs["groups"] = []

        if self.context["request"].method not in ("PATCH", "PUT") or self.instance is None:
            return attrs

        if self._reactivates_static_cohort(attrs):
            effective_filters = self._effective_filters_after_update(attrs)
            if effective_filters is not None and cohort_filters_have_values(effective_filters):
                self._validate_feature_flag_constraints(effective_filters, cohort_will_be_static=False)

        return attrs

    def _validate_readable_properties(self, attrs: dict) -> None:
        """Refuse criteria that filter on a person, group, or event property the member cannot read.

        A member who can't read a property could otherwise list the persons whose hidden value matches.
        The check covers the dynamic cohorts and actions the criteria reach, at any depth. A member can
        still save criteria that already use such a property when the save leaves them unchanged, which
        keeps a rename working. A member can also remove every such property. Any other change to those criteria is
        refused. A SQL expression filter can read any property, so a member with any restriction can't
        add one.
        """
        instance = self.instance
        # Flipping a static cohort to dynamic, or restoring a deleted cohort, activates its saved definition.
        restoring = instance is not None and instance.deleted and attrs.get("deleted") is False
        # A static cohort whose population is still running or waiting to retry calculates its criteria once restored.
        runs_static_criteria = self._reactivates_static_cohort(attrs) or (
            restoring and instance is not None and instance.is_calculating
        )
        reactivating = self._reactivates_static_cohort(attrs) or restoring
        # A query can read any property, and the cohort it fills runs it with no user.
        user = getattr(self.context.get("request"), "user", None)
        team = _team_from_serializer_context(self.context)
        new_query = attrs.get("query")
        # A delete stores the query it sends, so a later restore would run it.
        changes_query = bool(new_query) and (instance is None or new_query != instance.query)
        # Restoring a cohort, or making it dynamic, can run its stored query again.
        reruns_query = reactivating and bool(new_query or (instance is not None and instance.query))
        if new_query and team is not None and restricts_any_property(user, team):
            if changes_query or reruns_query:
                raise ValidationError(detail=QUERY_COHORT_REFUSAL, code="restricted_property")
            # update() refills a static cohort from any query a save sends. The editor resends the stored query on
            # every save, so dropping it keeps a rename working without running the query again.
            attrs.pop("query")
        elif reruns_query and team is not None and restricts_any_property(user, team):
            raise ValidationError(detail=QUERY_COHORT_REFUSAL, code="restricted_property")
        # A delete that sends new criteria still writes them. A later restore calculates them.
        if not (reactivating or "filters" in attrs or "groups" in attrs):
            return
        # Static criteria run once, when the cohort is created. The editor resends them on every save.
        # DRF reads an is_static that a form leaves out as false, so a save that makes the cohort dynamic is checked.
        if instance is not None and not runs_static_criteria and self._cohort_will_be_static():
            return

        candidate_filters = self._filters_that_run(attrs)
        if not _flat_properties(candidate_filters) and not _filters_have_unparseable_criterion(candidate_filters):
            return
        # Passing no attrs reads the stored definition.
        stored_filters = self._filters_that_run({})
        if not reactivating and stored_filters is not None and _same_criteria(candidate_filters, stored_filters):
            return

        if team is None:
            return
        refusal = unreadable_criteria_refusal(
            candidate_filters,
            stored_filters=stored_filters,
            team=team,
            user=user,
            can_read_resource=lambda resource: _token_can_read(self.context["request"], resource),
        )
        if refusal:
            raise ValidationError(detail=refusal, code="restricted_property")

    def _filters_that_run(self, attrs: dict) -> dict | None:
        filters = self._effective_filters_after_update(attrs)
        if filters is not None:
            return filters
        groups = attrs.get("groups", self.instance.groups if self.instance else None)
        if not groups:
            return None
        return {"properties": legacy_groups_criteria(groups).properties}

    def _parse_csv_upload(self, attrs: dict) -> ParsedCsvIds | None:
        # Runs in validate() so that every CSV rejection, the size and row limits included, happens before
        # create() or update() writes the cohort. create() and update() only enqueue the parsed IDs.
        csv_file = self.context["request"].FILES.get("csv")
        if csv_file is None:
            return None
        # Mirrors the conditions under which create() and update() use the file, so an ignored file is not parsed.
        is_static = attrs.get("is_static", self.instance.is_static if self.instance is not None else False)
        if not is_static or attrs.get("deleted"):
            return None
        # `size` is what the upload handler received, not the Content-Length header.
        if csv_file.size > settings.COHORT_CSV_UPLOAD_MAX_BYTES:
            raise ValidationError({"csv": [CSVConfig.file_too_large_message()]})
        return self._parse_csv_ids(csv_file)

    def _validate_no_new_hidden_event_criteria(self, attrs: dict) -> None:
        if self.context.get(ALLOW_HIDDEN_EVENT_CRITERIA_CONTEXT_KEY):
            return
        if self.instance is not None and "filters" not in attrs and "groups" not in attrs:
            return
        team = _team_from_serializer_context(self.context)
        new_properties = _flat_properties(self._effective_filters_after_update(attrs))
        if team is None or next(_hidden_event_references(new_properties), None) is None:
            return
        mode = get_flag_evaluations_read_config(team.organization_id, team_id=team.id).mode
        if mode == FlagEvaluationsMode.EVENTS:
            return
        # Passing no attrs reads the stored definition. Cohort.properties would rewrite the stored
        # legacy groups in place.
        existing_properties = _flat_properties(self._effective_filters_after_update({}))
        added = _added_unsupported_hidden_event_reference(new_properties, existing_properties, team)
        if added is not None:
            raise ValidationError(
                {"filters": f"You can't save this criterion on {added.event}. {added.reason}"},
                code="hidden_event",
            )

    @staticmethod
    def _cohort_error_message(exc: PydanticValidationError) -> str:
        """
        make pydantic's missing-field error read like the old
        'Missing required keys for <kind> filter: <field>' string.
        if we can't map it, fall back to the raw pydantic payload.
        """
        for err in exc.errors():
            # custom ValueError raised by model_validator
            if err["type"] == "value_error":
                msg = err["msg"]
                idx = msg.find("Missing required keys")
                if idx != -1:
                    return msg[idx:]  # strip the "Value error, " prefix

            # generic missing-field case
            if err["type"] == "missing":
                loc = [str(p) for p in err["loc"]]
                missing_field = loc[-1]
                for kind in ("behavioral", "cohort", "person"):
                    if kind in loc:
                        return f"Missing required keys for {kind} filter: {missing_field}"
        return str(exc.errors())

    def _validate_feature_flag_constraints(self, request_filters: dict, cohort_will_be_static: bool):
        if self.context["request"].method not in ("PATCH", "PUT"):
            return

        parsed_filter = parse_property_group_data(request_filters.get("properties"))
        instance = cast(Cohort, self.instance)
        if instance.is_static and cohort_will_be_static:
            return
        if _save_keeps_realtime_criteria(instance, request_filters, cohort_will_be_static):
            return

        flags = _filter_flags_referencing_cohort(
            _flags_with_cohort_filters(instance).filter(active=True).order_by("key"),
            instance,
            stop_traversal_at_static=True,
        )
        if not flags:
            return

        for prop in parsed_filter.flat:
            if prop.type == "behavioral":
                raise self._flag_lock_error(
                    flags, "Its criteria include events, so they can't change while these flags use it."
                )

            if prop.type == "cohort":
                self._validate_nested_cohort_behavioral_filters(prop, flags)

    def _flag_lock_error(self, flags: list[FeatureFlag], reason: str) -> serializers.ValidationError:
        names = _flag_names_suffix(self.context["request"], self._user_access_control(), flags)
        return serializers.ValidationError(
            detail=f"This cohort is used in {len(flags)} active feature flag(s){names}. {reason} "
            "Remove this cohort, or the cohort that includes it, from these flags, then save again. "
            "You can add it back once feature flags can target it.",
            code="behavioral_cohort_found",
        )

    def _validate_nested_cohort_behavioral_filters(self, prop: Any, flags: list[FeatureFlag]) -> None:
        try:
            nested_cohort = Cohort.objects.get(
                pk=prop.value, team__project_id=self.context["project_id"], deleted=False
            )
        except Cohort.DoesNotExist:
            # _validate_cohort_references reports a missing or deleted cohort with an error that names it.
            return
        dependency_cohorts = get_all_cohort_dependencies(nested_cohort, stop_traversal_at_static=True)

        for dependency_cohort in [nested_cohort, *dependency_cohorts]:
            # Static cohorts have materialized membership, any preserved behavioral
            # filters are display-only and never evaluated, so skip them.
            if dependency_cohort.is_static:
                continue
            if any(p.type == "behavioral" for p in dependency_cohort.properties.flat):
                # This check runs before _validate_cohort_references refuses a cohort the member can't view.
                visible = _viewable_cohort_ids([dependency_cohort], request_subject(self.context["request"]))
                label = cohort_label(dependency_cohort, bool(visible))
                raise self._flag_lock_error(
                    flags,
                    f"It includes cohort {label}, which has event criteria, "
                    "so this cohort's criteria can't change while these flags use it.",
                )

    def _reject_delete(self, cohort: Cohort, blocked_by: str, message: str, code: str | None = None) -> NoReturn:
        """Refuse a cohort deletion and record why, so the block is measurable.

        The rejection is a 400 the user never sees as an event otherwise, which left the
        frequency of this dead end unknown.
        """
        request = self.context["request"]
        report_user_action(
            request.user,
            "cohort deletion blocked",
            {"cohort_id": cohort.id, "blocked_by": blocked_by},
            team=cohort.team,
            request=request,
        )
        raise ValidationError(message, code=code)

    def _refuse_edit_out_of_realtime(
        self,
        cohort: Cohort,
        *,
        message: str,
        on_filters: bool,
        reason: CohortRealtimeUnavailableReason | None,
        backfill_reason: str | None = None,
    ) -> NoReturn:
        """Refuse an edit that would leave a cohort with realtime on that the pipeline never prepares.

        Like `_reject_delete`, it records the refusal, because a 400 is not an event otherwise.
        """
        request = self.context["request"]
        logger.info(
            "cohort_realtime_edit_refused",
            cohort_id=cohort.pk,
            team_id=cohort.team_id,
            reason=reason.value if reason is not None else None,
            backfill_reason=backfill_reason,
        )
        # The criteria in the metadata are the refused ones, and criteria can hold personal data.
        metadata = {key: value for key, value in cohort.get_analytics_metadata().items() if key != "filters"}
        report_user_action(
            request.user,
            "cohort realtime edit blocked",
            {**metadata, "cohort_id": cohort.pk, "reason": reason.value if reason is not None else backfill_reason},
            team=cohort.team,
            request=request,
        )
        raise ValidationError(
            {"filters": message} if on_filters else message, code=REALTIME_CRITERIA_UNSUPPORTED_ERROR_CODE
        )

    def _refuse_criteria_the_backfill_refuses(self, cohort: Cohort, *, judged: bool) -> None:
        if not judged or cohort.cohort_type != CohortType.REALTIME:
            return
        # The behavioral backfill predicate reads `condition_type`, and `save()` computes it only later.
        cohort.condition_type = Cohort.compute_condition_type(cohort.filters)
        backfill_reason = backfill_refusal(cohort)
        if backfill_reason is not None and _realtime_targeting_enabled(self.context):
            reason = realtime_unavailable_reason(cohort)
            self._refuse_edit_out_of_realtime(
                cohort,
                message=_backfill_refusal_message(reason),
                on_filters=True,
                reason=reason,
                backfill_reason=backfill_reason,
            )

    def _refuse_edit_that_types_it_off_realtime(self, cohort: Cohort, *, judged: bool, filters_changed: bool) -> None:
        if judged and cohort.cohort_type != CohortType.REALTIME and _realtime_targeting_enabled(self.context):
            reason = realtime_unavailable_reason(cohort)
            self._refuse_edit_out_of_realtime(
                cohort, message=_typed_off_realtime_message(reason), on_filters=filters_changed, reason=reason
            )

    def _user_access_control(self) -> Optional[UserAccessControl]:
        return getattr(self.context.get("view"), "user_access_control", None)

    def _claim_static_population(
        self,
        cohort: Cohort,
        source_field: Literal["query", "csv"],
        mode: CohortPopulationMode | str | None = None,
    ) -> None:
        # A query population can run on ClickHouse for hours, and each PATCH would otherwise queue another full run.
        # The claim sets is_calculating, and a query or CSV PATCH gets a 400 until it is cleared. A CSV import takes
        # the claim too, because it clears is_calculating when it finishes and would release a running population.
        # The conditional update locks the row, so two concurrent requests cannot both claim it. The task clears
        # is_calculating when it finishes, and the stuck-cohort sweep clears it if the task dies.
        from posthog.tasks.calculate_cohort import HAS_STATIC_POPULATION_SOURCE

        claimable = Q(is_calculating=False)
        if source_field == "csv":
            # Only a cohort with a query or filters can have a population that a CSV import would release, and the
            # sourced sweep frees that cohort if this request dies before it enqueues. The sourceless sweep cannot
            # tell an abandoned claim from a queued upload, so a CSV-only cohort skips the check, and the next upload
            # recovers it.
            claimable |= ~HAS_STATIC_POPULATION_SOURCE
        # The claim records its mode, which overwrites any mode a failed replace left behind, so that the stuck
        # cohort sweep never redispatches an old replace in place of this request's population. A CSV import
        # records none: its task never reads or clears a mode, and NULL already means append.
        # It also clears the marker. A replace worker checks its marker before every write, so a worker the sweep gave
        # up on but that is still running stops at its next check instead of pruning during this request's run.
        if source_field == "csv":
            claim_mode = None
        elif mode is not None:
            claim_mode = CohortPopulationMode(mode)
        else:
            claim_mode = CohortPopulationMode.APPEND

        # The request time is the floor a replace keeps members from: an add made after it, while the population
        # waits in the queue or between attempts, survives the prune.
        claimed_at = population_timestamp_now()
        claim_update: dict[str, Any] = {
            **PENDING_POPULATION_CLEARED,
            "is_calculating": True,
            "pending_population_mode": claim_mode,
            "population_claimed_at": claimed_at,
        }
        claimed = Cohort.objects.filter(claimable, pk=cohort.pk, team_id=cohort.team_id).update(**claim_update)
        if not claimed:
            raise ValidationError({source_field: ["This cohort is still being populated. Try again when it finishes."]})
        # Keep the in-memory instance aligned with the claim update for serialization and callers after update.
        for field, value in claim_update.items():
            setattr(cohort, field, value)

    def _enqueue_query_population(self, cohort: Cohort) -> None:
        from posthog.tasks.calculate_cohort import insert_cohort_from_query

        try:
            insert_cohort_from_query.delay(cohort.pk, self.context["team_id"])
        except Exception as e:
            # Without a release, every retry is rejected for a run that was never queued.
            Cohort.objects.filter(pk=cohort.pk, team_id=cohort.team_id).update(
                is_calculating=False,
                **PENDING_POPULATION_CLEARED,
            )
            cohort.is_calculating = False
            for field, value in PENDING_POPULATION_CLEARED.items():
                setattr(cohort, field, value)
            capture_exception(e, additional_properties={"cohort_id": cohort.pk, "team_id": cohort.team_id})
            raise ValidationError(
                {"query": ["Couldn't start populating this cohort. Try again in a few minutes."]}
            ) from e

    def update(self, cohort: Cohort, validated_data: dict, *args: Any, **kwargs: Any) -> Cohort:  # type: ignore
        request = self.context["request"]
        previous_filters = cohort.filters
        existing_has_criteria = cohort_filters_have_values(cohort.filters)
        filters_changed = "filters" in validated_data and not _same_criteria(
            validated_data.get("filters"), cohort.filters
        )

        parsed_csv = validated_data.pop("_parsed_csv", None)
        create_in_folder = validated_data.pop("_create_in_folder", None)
        if create_in_folder is not None:
            cohort._create_in_folder = create_in_folder or None

        was_static = cohort.is_static
        was_realtime = cohort.cohort_type == CohortType.REALTIME and not cohort.is_static
        keeps_realtime_criteria = "filters" in validated_data and _save_keeps_realtime_criteria(
            cohort, validated_data["filters"], will_be_static=validated_data.get("is_static", cohort.is_static)
        )
        held_a_realtime_slot = cohort.realtime_enabled and was_realtime and not cohort.deleted

        cohort.name = validated_data.get("name", cohort.name)
        cohort.description = validated_data.get("description", cohort.description)
        cohort.groups = validated_data.get("groups", cohort.groups)
        cohort.is_static = validated_data.get("is_static", cohort.is_static)
        cohort.cohort_type = validated_data.get("cohort_type", cohort.cohort_type)
        cohort.query = validated_data.get("query", cohort.query)

        # Process bytecode for filters if they're being updated. Static cohorts
        # define membership by an explicit list of person IDs, so their
        # cohort_type must never be overridden by the filter-based calculation.
        if "filters" in validated_data and not keeps_realtime_criteria:
            filters = validated_data["filters"]
            if filters and not cohort.is_static:
                clean_filters, computed_cohort_type, _ = validate_filters_and_compute_realtime_support(
                    filters,
                    cohort.team,
                    current_cohort_type=cohort.cohort_type,
                    cohort_count=cohort.count,
                )
                cohort.filters = clean_filters
                cohort.cohort_type = computed_cohort_type
            else:
                cohort.filters = filters
        elif keeps_realtime_criteria:
            # `cohort_type` is writable, so without this a request that keeps the criteria could take the
            # cohort off realtime.
            cohort.cohort_type = CohortType.REALTIME

        # A criteria edit that moves a behavioral leaf of a cohort with realtime on queues a behavioral backfill.
        # The backfill refuses a cohort whose flag calls it can't read. The cohort would then never be ready.
        # Unlike the refusals after the workflows check, it also judges a cohort that was daily or deleted, and a user
        # outside the realtime rollout, so it can't share their `judged` condition or their rollout gate.
        if (
            filters_changed
            and cohort.realtime_enabled
            and not cohort.is_static
            and cohort.cohort_type == CohortType.REALTIME
            and _criteria_edit_queues_behavioral_run(cohort, previous_filters)
        ):
            refusal = flag_calls_table_refusal(cohort)
            if refusal is not None:
                logger.info(
                    "cohort_realtime_criteria_edit_refused",
                    cohort_id=cohort.pk,
                    team_id=cohort.team_id,
                    reason=refusal,
                )
                raise ValidationError(
                    {"filters": REALTIME_CRITERIA_UNSUPPORTED_MESSAGE}, code=REALTIME_CRITERIA_UNSUPPORTED_ERROR_CODE
                )

        # A cohort that stops being realtime stops emitting membership changes, so its workflows would
        # never trigger and their branches would read frozen membership, with no error anywhere.
        stops_realtime = was_realtime and (cohort.is_static or cohort.cohort_type != CohortType.REALTIME)
        # A criteria edit makes the stream processor re-evaluate every person and send `entered` again for
        # current members, so cohort-triggered workflows would run again for people who never left.
        if stops_realtime or filters_changed:
            workflows_relying_on_cohort = _workflows_relying_on_cohort(cohort)
            if workflows_relying_on_cohort:
                count = len(workflows_relying_on_cohort)
                names = _workflow_names_suffix(
                    request, self._user_access_control(), cohort.team_id, workflows_relying_on_cohort
                )
                if stops_realtime:
                    raise ValidationError(
                        f"This change stops the cohort updating in real time, and {count} "
                        f"active workflow(s) rely on that{names}. "
                        "Please remove the cohort from these workflows before making this change.",
                        code=COHORT_USED_BY_WORKFLOWS_ERROR_CODE,
                    )
                raise ValidationError(
                    f"This cohort is used in {count} active workflow(s){names}. Changing its criteria would send "
                    "its current members through them again. "
                    "Please remove the cohort from these workflows before changing its criteria.",
                    code=COHORT_USED_BY_WORKFLOWS_ERROR_CODE,
                )

        # Both checks run after the workflows check, so a cohort an active workflow relies on keeps the refusal that
        # names the workflows. Each asks for the rollout gate last, only for an edit it would refuse, because the flag
        # lookup can make a remote call. A user outside the rollout can't see or turn off realtime for the cohort.
        judged = (
            was_realtime
            and cohort.realtime_enabled
            and not cohort.is_static
            and not cohort.deleted
            and (filters_changed or not validated_data.get("deleted"))
        )
        self._refuse_criteria_the_backfill_refuses(cohort, judged=judged and filters_changed)
        self._refuse_edit_that_types_it_off_realtime(cohort, judged=judged, filters_changed=filters_changed)

        deleted_state = cast(bool | None, validated_data.get("deleted"))

        # The plan's limits judge new criteria, and an edit that brings back a cohort that is on. Such a cohort keeps its
        # switch while it is daily, static or deleted, and holds no slot then, so the edit takes a slot without a
        # turn-on. A user who doesn't see realtime cohorts is not judged, because they can't see or turn off the
        # cohorts that hold the slots. The turn-on after the save still checks the plan for the cohorts it turns on.
        holds_a_realtime_slot = (
            cohort.realtime_enabled
            and cohort.cohort_type == CohortType.REALTIME
            and not cohort.is_static
            and not (cohort.deleted if deleted_state is None else deleted_state)
        )
        judge_plan_limits = (
            holds_a_realtime_slot
            and (filters_changed or not held_a_realtime_slot)
            and _realtime_targeting_enabled(self.context)
        )

        incoming_has_criteria = cohort_filters_have_values(validated_data.get("filters"))
        if cohort.is_static and filters_changed and (existing_has_criteria or incoming_has_criteria):
            raise ValidationError(
                "Editing the criteria of a static cohort is not supported yet. Create a new static cohort instead."
            )

        is_deletion_change = deleted_state is not None and cohort.deleted != deleted_state
        if is_deletion_change:
            if deleted_state:
                flags_with_cohort = get_flags_blocking_cohort_deletion(cohort)
                if flags_with_cohort:
                    visible_flags = _visible_flags(request, self._user_access_control(), flags_with_cohort)
                    names = _names_suffix([flag.name or flag.key for flag in visible_flags], len(flags_with_cohort))
                    message = (
                        f"This cohort is used in {len(flags_with_cohort)} feature flag(s){names}. "
                        "Remove the cohort from these flags, or archive the flags, before deleting it."
                    )
                    # Resuming a survey enables its targeting flag. That save fails once the flag is archived.
                    visible_flag_ids = [flag.id for flag in visible_flags]
                    if (
                        visible_flag_ids
                        and Survey.objects.filter(
                            Q(targeting_flag_id__in=visible_flag_ids)
                            | Q(internal_targeting_flag_id__in=visible_flag_ids)
                            | Q(internal_response_sampling_flag_id__in=visible_flag_ids),
                            team__project_id=cohort.team.project_id,
                        ).exists()
                    ):
                        message += " For a survey's targeting flag, change the survey's targeting or delete the survey instead."
                    self._reject_delete(cohort, "feature_flags", message)

                workflows_with_cohort = _workflows_relying_on_cohort(cohort)
                if workflows_with_cohort:
                    names = _workflow_names_suffix(
                        request, self._user_access_control(), cohort.team_id, workflows_with_cohort
                    )
                    self._reject_delete(
                        cohort,
                        "workflows",
                        f"This cohort is used in {len(workflows_with_cohort)} active workflow(s){names}. "
                        "Please remove the cohort from these workflows before deleting it.",
                        code=COHORT_USED_BY_WORKFLOWS_ERROR_CODE,
                    )

                # Check if cohort is used in test_account_filters
                teams_using_cohort = get_environments_using_cohort_in_test_account_filters(cohort)

                if teams_using_cohort:
                    # The environment id is part of the name because environments in one project
                    # often share a name, and the settings page only shows the current one.
                    team_names = [f"{team.name} (environment {team.id})" for team in teams_using_cohort]
                    self._reject_delete(
                        cohort,
                        "test_account_filters",
                        f"This cohort is used in 'Filter out internal and test users' for {len(teams_using_cohort)} environment(s): {', '.join(team_names)}. "
                        "Please remove the cohort from these test account filters before deleting it.",
                    )

                # Check if cohort is used in insights
                insights_using_cohort = get_insights_using_cohort(cohort)

                if insights_using_cohort.exists():
                    count = insights_using_cohort.count()
                    insight_names = [
                        insight.name or insight.derived_name or "Unnamed" for insight in insights_using_cohort[:5]
                    ]
                    names_str = ", ".join(insight_names)
                    if count > 5:
                        names_str = f"{names_str}, and {count - 5} more"
                    self._reject_delete(
                        cohort,
                        "insights",
                        f"This cohort is used in {count} insight(s): {names_str}. "
                        "Please remove the cohort from these insights before deleting it.",
                    )

                experiments = experiments_using_cohort(project_id=cohort.team.project_id, cohort_id=cohort.id)
                if experiments:
                    visible_experiments = _visible_experiments(request, self._user_access_control(), experiments)
                    names = _names_suffix(
                        [experiment.name or "Unnamed" for experiment in visible_experiments], len(experiments)
                    )
                    self._reject_delete(
                        cohort,
                        "experiments",
                        f"This cohort is used in {len(experiments)} experiment(s){names}. "
                        "Remove the cohort from their exposure criteria and metrics, or archive the experiments that "
                        "have ended, before deleting it.",
                    )

                # Check if cohort is used as criteria in other cohorts
                dependent_cohorts = get_cohorts_using_cohort(cohort)

                if dependent_cohorts.exists():
                    count = dependent_cohorts.count()
                    cohort_names = [c.name or "Unnamed" for c in dependent_cohorts[:5]]
                    names_str = ", ".join(cohort_names)
                    if count > 5:
                        names_str = f"{names_str}, and {count - 5} more"
                    self._reject_delete(
                        cohort,
                        "cohorts",
                        f"This cohort is used as criteria in {count} other cohort(s): {names_str}. "
                        "Please remove this cohort from those cohort definitions before deleting it.",
                    )

            relevant_team_ids = Team.objects.filter(project_id=cohort.team.project_id).values_list("id", flat=True)
            if deleted_state is not None:
                cohort.deleted = deleted_state
            if deleted_state:
                # De-attach from experiments
                cohort.experiment_set.set([])

                AsyncDeletion.objects.bulk_create(
                    [
                        AsyncDeletion(
                            deletion_type=DeletionType.Cohort_full,
                            team_id=team_id,
                            # Only appending `team_id` if it's not the same as the cohort's `team_id``, so that
                            # the migration to environments does not accidentally cause duplicate `AsyncDeletion`s
                            key=f"{cohort.pk}_{cohort.version}{('_' + str(team_id)) if team_id != cohort.team_id else ''}",
                        )
                        for team_id in relevant_team_ids
                    ],
                    ignore_conflicts=True,
                )
        elif not cohort.is_static:
            cohort.is_calculating = True

        if will_create_loops(cohort):
            raise ValidationError("Cohorts cannot reference other cohorts in a loop.")

        population_mode = validated_data.pop("population_mode", None)
        import_from_csv = not deleted_state and cohort.is_static and parsed_csv is not None
        populate_from_query = (
            not deleted_state and cohort.is_static and parsed_csv is None and bool(validated_data.get("query"))
        )
        # The row was read when the request started. Writing the realtime switch or a stamp from it would undo a
        # turn-on, a turn-off or a finalizer stamp that committed since. save() still writes the stamps an edit clears.
        update_fields = [
            field.name
            for field in Cohort._meta.concrete_fields
            if not field.primary_key
            and field.name not in COHORT_REALTIME_SWITCH_FIELDS
            and field.name not in STATIC_POPULATION_RUN_FIELDS
        ]
        with transaction.atomic():
            # Judged in the save's transaction, under the lock turn-ons take, so no other turn-on or edit takes a slot
            # between the count and the save. A restore cancels its pending deletion in the same transaction, so a
            # refused restore keeps it.
            if judge_plan_limits:
                try:
                    refuse_edit_over_plan_limits(
                        cohort, held_a_slot=held_a_realtime_slot, can_edit=_can_edit(self._user_access_control())
                    )
                except RealtimeLimitReached as error:
                    _report_realtime_limit_reached(request, cohort, error, "edit")
                    raise ValidationError(str(error), code=REALTIME_LIMIT_REACHED_ERROR_CODE) from error
            if is_deletion_change and deleted_state is False:
                AsyncDeletion.objects.filter(
                    deletion_type=DeletionType.Cohort_full,
                    key__startswith=f"{cohort.pk}_{cohort.version}",  # We target this _prefix_, so all teams are covered
                ).delete()
            if import_from_csv or populate_from_query:
                self._claim_static_population(
                    cohort,
                    "csv" if import_from_csv else "query",
                    mode=population_mode,
                )
            if cohort.is_static:
                cohort.save(
                    update_fields=[field for field in update_fields if field not in COHORT_RECALCULATION_FIELDS]
                )
            else:
                dynamic_update_fields = [*update_fields, "is_calculating"]
                if was_static:
                    # Clear any in-flight static replace claim in the same UPDATE so a running replace sees the
                    # cleared marker and stops instead of overwriting the dynamic cohort's count or is_calculating.
                    for field, value in PENDING_POPULATION_CLEARED.items():
                        setattr(cohort, field, value)
                    dynamic_update_fields.extend(PENDING_POPULATION_CLEARED)
                # Dynamic edits mark the cohort for recalculation above, so include is_calculating here even though
                # STATIC_POPULATION_RUN_FIELDS excludes it from the shared update_fields list.
                cohort.save(update_fields=dynamic_update_fields)

        if not deleted_state:
            if import_from_csv:
                # You can't update a static cohort using the trend/stickiness thing
                self._enqueue_csv_ids(parsed_csv, cohort)
            elif populate_from_query:
                self._enqueue_query_population(cohort)
            elif not cohort.is_static:
                cohort.enqueue_calculation(initiating_user=request.user)
            # A cohort that is on can only be ready when every cohort it includes is on too. A restore needs this as
            # well, because turning off an included cohort ignores parents that are deleted.
            if filters_changed or (is_deletion_change and deleted_state is False):
                _turn_realtime_on_after_save(
                    turn_realtime_on_for_included_cohorts, cohort, request, self._user_access_control(), "edit"
                )

        report_user_action(
            request.user,
            "cohort updated",
            {
                **cohort.get_analytics_metadata(),
                "updated_by_creator": request.user == cohort.created_by,
            },
            team=cohort.team,
            request=request,
        )

        return cohort

    def to_representation(self, instance):
        representation = super().to_representation(instance)
        # Skip when the slim list dropped `filters`; computing
        # `properties.to_dict()` is the expensive part we're avoiding there.
        if "filters" in self.fields:
            representation["filters"] = (
                instance.filters if instance.filters else {"properties": instance.properties.to_dict()}
            )
        return representation


def _used_in_block(page: list[dict], total: int) -> dict[str, Any]:
    """Build one ``{results, total, has_more}`` block of the used_in response."""
    return {"results": page, "total": total, "has_more": total > len(page)}


def _hidden_reference_count(all_references: QuerySet, visible_references: QuerySet, visible_total: int) -> int:
    # filter_queryset_by_access_level returns the queryset it was given when it applies no filter,
    # so that case skips a second run of the reference predicate.
    if visible_references is all_references:
        return 0
    return max(all_references.count() - visible_total, 0)


def _workflows_block(
    request: Request, user_access_control: Optional[UserAccessControl], cohort: Cohort
) -> dict[str, Any]:
    workflows = _workflows_relying_on_cohort(cohort)
    visible = _visible_workflows(request, user_access_control, cohort.team_id, workflows)
    page = [
        {"id": workflow.id, "name": workflow.name, "status": workflow.status}
        for workflow in visible[:COHORT_USED_IN_PAGE_SIZE]
    ]
    return {**_used_in_block(page, len(workflows)), "hidden": len(workflows) - len(visible)}


def _truncate_used_in_queryset(qs: QuerySet) -> tuple[list[dict], int]:
    """Return up to COHORT_USED_IN_PAGE_SIZE rows plus the total count.

    Fetches one row past the cap so the common short-list case derives the total
    from the page itself; the expensive predicate only runs a second time (via
    ``count()``) when the cap is actually exceeded.
    """
    page = list(qs[: COHORT_USED_IN_PAGE_SIZE + 1])
    if len(page) <= COHORT_USED_IN_PAGE_SIZE:
        return page, len(page)
    return page[:COHORT_USED_IN_PAGE_SIZE], qs.count()


def _flags_with_cohort_filters(cohort: Cohort) -> QuerySet[FeatureFlag]:
    """Return non-deleted flags in the cohort's project whose filters contain any cohort property.

    DB-side pre-filter for the ``get_cohort_ids()`` expansion in the callers below, so
    only flags that reference some cohort are loaded into Python instead of every flag
    in the project. Matching any cohort-type property — rather than this specific cohort
    id — is required for correctness: a flag that only transitively references this
    cohort (via another cohort) still directly references some cohort, so this predicate
    is a strict superset of the flags the expansion can match.
    """
    return (
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (static predicate, no user input)
        FeatureFlag.objects.filter(team__project_id=cohort.team.project_id, deleted=False)
        .extra(where=["""jsonb_path_exists(filters, '$.** ? (@.type == "cohort")')"""])
        .select_related("team")
        .defer(*(f"team__{attr}" for attr in DEPRECATED_ATTRS))
    )


def _flags_with_readable_config(flags: Iterable[FeatureFlag]) -> Iterator[FeatureFlag]:
    """Rows whose stored config the cohort walks below can read: config version 1 or 2.

    A document in no readable format is skipped rather than read as a flag with no
    conditions. Lazy, so a caller that short-circuits stops at the first match.
    """
    return (flag for flag in flags if not isinstance(decode_config(flag.filters), UnsupportedConfig))


def _directly_referenced_cohort_ids(flags: list[FeatureFlag]) -> set[int]:
    """Cohort ids each flag references directly, the ones ``FeatureFlag.get_cohort_ids`` starts from.

    Used to bulk-load those cohorts so the expansion doesn't point-query them one at a time.
    An id that is not an integer is left to the expansion, which skips it.
    """
    return {cohort_id for flag in flags for cohort_id in references(decode_config(flag.filters)).cohort_ids}


def _filter_flags_referencing_cohort(
    flags: QuerySet[FeatureFlag], cohort: Cohort, *, stop_traversal_at_static: bool = False
) -> list[FeatureFlag]:
    """Expand each flag's cohort references in Python and keep flags that reach this cohort.

    The cache is seeded with the target cohort and bulk-loaded with every cohort the
    flags reference directly, so ``get_cohort_ids()`` only point-queries for cohorts
    nested behind another cohort's filters. Seeding the target also means a soft-deleted
    target still resolves: ``used_in`` reports flags referencing a deleted cohort, which
    matches the insights and cohorts blocks (neither checks the target's deleted state).
    """
    flag_list = list(_flags_with_readable_config(flags))
    seen_cohorts_cache: dict[int, CohortOrEmpty] = {cohort.id: cohort}
    direct_ids = _directly_referenced_cohort_ids(flag_list) - seen_cohorts_cache.keys()
    if direct_ids:
        for direct_cohort in Cohort.objects.filter(
            pk__in=direct_ids, team__project_id=cohort.team.project_id, deleted=False
        ):
            seen_cohorts_cache[direct_cohort.pk] = direct_cohort
        for missing_id in direct_ids - seen_cohorts_cache.keys():
            seen_cohorts_cache[missing_id] = ""
    return [
        flag
        for flag in flag_list
        if cohort.id
        in flag.get_cohort_ids(
            seen_cohorts_cache=seen_cohorts_cache,
            stop_traversal_at_static=stop_traversal_at_static,
            # A non-integer id cannot reach this cohort. Raising on it would fail the whole lookup.
            invalid_cohort_ids="skip",
        )
    ]


def get_flags_blocking_cohort_deletion(cohort: Cohort) -> list[FeatureFlag]:
    """Return non-deleted, non-archived feature flags that reference this cohort.

    The flag evaluator skips deleted cohorts. A flag that still references one fails every
    evaluation. A disabled flag blocks deletion because some writers enable a flag without the
    flag API's validation. For example, starting a survey enables its targeting flag directly.
    A deleted or archived flag does not block deletion. A database constraint keeps an archived
    flag disabled. The flag API rejects a restore or unarchive of a flag that targets a deleted
    cohort.
    """
    return _filter_flags_referencing_cohort(
        _flags_with_cohort_filters(cohort).filter(archived=False),
        cohort,
        stop_traversal_at_static=True,
    )


def get_insights_using_cohort(cohort: Cohort) -> QuerySet[Insight]:
    """Return insights that reference this cohort in their query filters or breakdown.

    The LIKE guard is load-bearing: any insight the jsonpath or breakdown branch can
    match necessarily contains the literal ``"cohort"`` in its query JSON, so the guard
    is a strict superset that short-circuits the recursive (un-indexable) jsonpath for
    insights mentioning no cohort at all. It also keeps the planner's row estimate
    selective; without it, ORDER BY/LIMIT on large teams degrades to a whole-table
    primary-key walk.
    """
    return (
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (parameterized via params)
        Insight.objects.filter(
            team_id=cohort.team_id,
            deleted=False,
        )
        .extra(
            where=[
                """query::text LIKE %s
                AND (
                    jsonb_path_exists(query, '$.** ? (@.type == "cohort" && @.value == %s)', '{"cohort_id": %s}'::jsonb)
                    OR (
                        query->'source'->'breakdownFilter'->>'breakdown_type' = 'cohort'
                        AND query->'source'->'breakdownFilter'->'breakdown' @> '[%s]'::jsonb
                    )
                )"""
            ],
            params=['%"cohort"%', cohort.id, cohort.id, cohort.id],
        )
        .order_by("id")
    )


def get_cohorts_using_cohort(cohort: Cohort) -> QuerySet[Cohort]:
    """Return other cohorts that include this cohort as criteria."""
    # Legacy groups can store the cohort id as a string.
    path_vars = json.dumps({"id": cohort.id, "id_text": str(cohort.id)})
    return (
        # nosemgrep: python.django.security.audit.query-set-extra.avoid-query-set-extra (parameterized via params)
        Cohort.objects.filter(
            team__project_id=cohort.team.project_id,
            deleted=False,
        )
        .exclude(id=cohort.id)
        .extra(
            where=[
                # Cohort.properties reads groups only when filters is empty.
                """jsonb_path_exists(COALESCE(NULLIF(filters, '{}'::jsonb), groups), '$.** ? (@.type == "cohort" && (@.value == $id || @.value == $id_text))', %s::jsonb)"""
            ],
            params=[path_vars],
        )
        .order_by("id")
    )


def get_environments_using_cohort_in_test_account_filters(cohort: Cohort) -> list[Team]:
    """Return environments in the cohort's project whose test account filters reference it.

    The scan covers every environment in the project, not just the cohort's own, because
    test account filters are stored per environment and any one of them keeps the cohort alive.
    """
    candidate_teams = Team.objects.filter(
        project_id=cohort.team.project_id,
        test_account_filters__contains=[{"type": "cohort"}],
    ).order_by("id")
    return [
        team
        for team in candidate_teams
        if any(
            filter_item.get("type") == "cohort" and filter_item.get("value") == cohort.id
            for filter_item in team.test_account_filters
        )
    ]


def _realtime_unavailable_message(root_team_id: int, *, turning_on: bool) -> str:
    from products.cohorts.backend.facade.realtime_join import (  # noqa: PLC0415 - circular via posthog.cohort_resave
        RealtimeCohortsJoinState,
        join_state,
    )

    # A join changes no cohort's switch, but it starts realtime for every cohort whose switch is on. So telling a
    # caller who is turning realtime off to join would do the opposite of what they asked.
    if turning_on:
        match join_state(root_team_id):
            case RealtimeCohortsJoinState.AVAILABLE:
                return (
                    "This project hasn't joined the real-time cohorts beta. A project member can join from Feature "
                    "previews in PostHog, or with a personal API key or OAuth token that has the cohort:write scope."
                )
            case RealtimeCohortsJoinState.SETTING_UP:
                return "Real-time cohorts are being set up for this project. Try again in a few minutes."
    return "Real-time cohorts aren't available for this project."


@extend_schema(extensions={"x-product": "cohorts"})
@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Optional. Match against cohort `name`. Returns exact (case-insensitive substring) "
                    "matches only; if no exact match exists, returns similar (fuzzy trigram — typos, "
                    "transpositions, prefix-as-you-type) matches instead. Each result's `search_match_type` "
                    "is `exact` or `similar`. Results are ordered by relevance. When omitted, cohorts are ordered newest-first. Capped at "
                    "200 characters; longer queries return a 400 error."
                ),
            ),
            OpenApiParameter(
                name="hide_behavioral_cohorts",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Set true to exclude behavioral (event-based) cohorts, which can't be used in feature flags or batch workflow audiences.",
            ),
            OpenApiParameter(
                name="type",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                enum=["static", "dynamic"],
                description="Optional. `static` returns only static cohorts, `dynamic` only dynamic ones.",
            ),
            OpenApiParameter(
                name="created_by_id",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Optional. Return only cohorts created by the user with this id.",
            ),
            OpenApiParameter(
                name="basic",
                type=bool,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Return a basic payload that omits the `query`, `groups`, "
                    "`last_error_message`, and `experiment_set` fields (`filters` is kept). "
                    "Useful for pickers that only need id/name/count."
                ),
            ),
        ]
    )
)
class CohortViewSet(TeamAndOrgViewSetMixin, ForbidDestroyModel, viewsets.ModelViewSet):
    queryset = Cohort.objects.all()
    serializer_class = CohortSerializer
    scope_object = "cohort"

    def _is_basic_list_request(self) -> bool:
        # `?basic=true` on the list endpoint: trimmed payload + deferred columns.
        # Single source of truth for both the queryset and serializer paths so they
        # can't drift if the default changes or `basic` is wired into another action.
        return self.action == "list" and str_to_bool(self.request.query_params.get("basic", "0"))

    def get_serializer_context(self) -> dict[str, Any]:
        context = super().get_serializer_context()
        context["basic_cohort_list"] = self._is_basic_list_request()
        return context

    def _filter_queryset_by_parents_lookups(self, queryset: QuerySet) -> QuerySet:
        # The default project scoping filters on `team__project_id`, a JOIN to `posthog_team`.
        # With that JOIN, Postgres reads and sorts every cohort of the project before it applies
        # the page limit. A filter on `team_id` lets `cohort_team_created_idx` serve the
        # `-created_at` page directly. A project and its only team share an id. This filter
        # therefore selects the same rows as the default. The API cannot add a second team to a
        # project, because `ProjectEnvironmentsViewSet` rejects every request.
        if set(self.parents_query_dict) != {"project_id"}:
            return super()._filter_queryset_by_parents_lookups(queryset)
        # `RootTeamQuerySet.filter` rewrites a `team_id=` keyword into an `OR` over the parent team.
        # That `OR` JOINs `posthog_team`. A `Q` object skips the rewrite, as the default
        # `team__project_id` filter does.
        return queryset.filter(Q(team_id=self.team_id))

    def _filter_request(self, request: Request, queryset: QuerySet) -> tuple[QuerySet, bool]:
        # Returns (queryset, search_ordered). `search_ordered` is True only when a non-blank
        # search applied trigram relevance ordering, so the caller knows not to re-impose the
        # default ordering on top of it.
        filters = request.GET.dict()
        search_ordered = False

        for key in filters:
            if key == "type":
                cohort_type = filters[key]
                if cohort_type == "static":
                    queryset = queryset.filter(is_static=True)
                elif cohort_type == "dynamic":
                    queryset = queryset.filter(is_static=False)
            elif key == "created_by_id":
                queryset = queryset.filter(created_by_id=request.GET["created_by_id"])
            elif key == "search":
                search = request.GET["search"]
                if len(search) > MAX_SEARCH_LENGTH:
                    raise serializers.ValidationError(
                        {"search": f"Search query must be {MAX_SEARCH_LENGTH} characters or fewer."}
                    )
                if normalize_search_term(search):
                    queryset = apply_trigram_search(
                        queryset,
                        search,
                        span_prefix="cohort.search",
                        fields=(NAME_FIELD,),
                        tiebreakers=("-created_at",),
                    )
                    search_ordered = True

        return queryset, search_ordered

    def safely_get_queryset(self, queryset) -> QuerySet:
        search_ordered = False
        # `_is_basic_list_request()` returns False for non-list actions, so computing it once
        # up front is safe and keeps the queryset and serializer paths reading the same flag.
        is_basic_list = self._is_basic_list_request()
        if self.action == "list":
            queryset = queryset.filter(deleted=False)

            # Hides behavioral cohorts that can't be used in feature flags from the flag property filter UI.
            # When realtime cohort flag targeting is enabled, realtime cohorts that have been
            # backfilled are allowed through.
            if self.request.query_params.get("hide_behavioral_cohorts", "false").lower() == "true":
                allow_realtime_backfilled = is_realtime_cohort_flag_targeting_enabled(self.request, team=self.team)
                # The flag's cohort typeahead hits this endpoint on every keystroke, so the
                # behavioral set is computed once per team and cached (invalidated on cohort
                # writes); see get_flag_excluded_behavioral_cohort_ids.
                behavioral_cohort_ids = get_flag_excluded_behavioral_cohort_ids(
                    self.team_id, allow_realtime_backfilled=allow_realtime_backfilled
                )
                queryset = queryset.exclude(id__in=behavioral_cohort_ids)

            # add additional filters provided by the client
            queryset, search_ordered = self._filter_request(self.request, queryset)

            # `?basic=true` callers never read `query`, so skip reading it off disk (the
            # serializer drops it too; see CohortSerializer.__init__). `groups` is dropped
            # from the payload but kept on disk: `to_representation`'s `filters` fallback reads
            # `instance.properties`, which reads `groups`, so deferring it would add a per-row
            # query for rows with a falsy `filters`. `filters` stays in the payload — the flag
            # intent warning reads it off `cohortsById`.
            if is_basic_list:
                queryset = queryset.defer("query")

        # `created_by` and `team` are forward FKs, so `select_related` JOINs them in one query
        # instead of the extra round-trips `prefetch_related` costs. The list serializer never
        # reads `cohort.team`, so the list path only `select_related`s `created_by`, and the cohort
        # SELECT does not read the full team payload (heavy JSON and array columns) per row. Detail
        # and write actions do read `cohort.team`, so they keep the hydrating JOIN but re-apply
        # `.defer(*DEPRECATED_ATTRS)` — mirroring `TeamManager`'s lazy-load defer — so the deprecated
        # taxonomy columns, which TOAST out to megabytes per team, stay off it.
        if self.action == "list":
            queryset = queryset.select_related("created_by")
        else:
            queryset = queryset.select_related("created_by", "team").defer(
                *(f"team__{attr}" for attr in DEPRECATED_ATTRS)
            )

        # `experiment_set` is a reverse relation (a prefetch) and the per-row correlated
        # subquery over CohortCalculationHistory only feeds `last_error_message`. The basic
        # list payload drops both, so skip the prefetch and the per-row subquery there — the
        # hot-path fetch would otherwise run a subquery per row for teams with thousands of
        # cohorts.
        if not is_basic_list:
            last_error_code_subquery = Subquery(
                _completed_calculations_newest_first(OuterRef("pk")).values("error_code")[:1]
            )
            queryset = queryset.prefetch_related("experiment_set").annotate(last_error_code=last_error_code_subquery)

        if not search_ordered:
            queryset = queryset.order_by("-created_at")

        return queryset

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        return drop_similar_when_exact_exists(super().filter_queryset(queryset))

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="limit",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Maximum number of persons to return per page (defaults to 100).",
            ),
            OpenApiParameter(
                name="offset",
                type=int,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Number of persons to skip before starting to return results.",
            ),
        ],
        responses={200: CohortPersonsResponseSerializer},
    )
    @action(
        methods=["GET"],
        detail=True,
        renderer_classes=[
            *api_settings.DEFAULT_RENDERER_CLASSES,
            csvrenderers.PaginatedCSVRenderer,
        ],
        required_scopes=["cohort:read", "person:read"],
    )
    def persons(self, request: Request, **kwargs) -> Response:
        cohort: Cohort = self.get_object()
        team = self.team
        assert request.user.is_authenticated

        paging = paging_params(request)
        limit = paging.limit
        offset = paging.offset
        is_csv_request = self.request.accepted_renderer.format == "csv" or request.GET.get("is_csv_export")
        if is_csv_request and not limit:
            limit, offset = CSV_EXPORT_LIMIT, 0
        elif not limit:
            limit = 100

        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT)
        cohort_properties: list[dict] = [{"type": "cohort", "key": "id", "value": cohort.pk}]
        caller_properties = parse_actor_property_filters(request.GET.get("properties"))
        require_query_read_for_hogql_filters(request, caller_properties)
        cohort_properties.extend(caller_properties)

        actors_query = ActorsQuery(
            select=["id"],
            properties=cohort_properties,
            search=request.GET.get("search") or None,
            # Match the legacy PersonQuery ordering (created_at DESC, id DESC) so pagination
            # leads with the newest members; ActorsQuery otherwise defaults to id ASC.
            orderBy=["created_at DESC", "id DESC"],
            limit=limit,
            offset=offset,
        )
        actors_response = ActorsQueryRunner(team=team, query=actors_query).run(ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        actor_ids = [row[0] for row in actors_response.results]
        with personhog_caller_tag("cohorts/persons"):
            serialized_actors = get_serialized_people(team, actor_ids, distinct_id_limit=10)

        _should_paginate = len(actor_ids) >= limit

        next_url = format_query_params_absolute_url(request, offset + limit) if _should_paginate else None
        previous_url = format_query_params_absolute_url(request, offset - limit) if offset - limit >= 0 else None
        if is_csv_request:
            KEYS_ORDER = [
                "id",
                "email",
                "name",
                "created_at",
                "properties",
                "distinct_ids",
            ]
            DELETE_KEYS = [
                "value_at_data_point",
                "uuid",
                "type",
                "is_identified",
                "matched_recordings",
            ]
            for actor in serialized_actors:
                if actor["properties"].get("email"):
                    actor["email"] = actor["properties"]["email"]  # type: ignore
                    del actor["properties"]["email"]
            serialized_actors = [
                {  # type: ignore
                    k: v
                    for k, v in sorted(
                        actor.items(),
                        key=lambda item: KEYS_ORDER.index(item[0]) if item[0] in KEYS_ORDER else 999999,
                    )
                    if k not in DELETE_KEYS
                }
                for actor in serialized_actors
            ]

        # TEMPORARY: Work out usage patterns of this endpoint
        renderer = SafeJSONRenderer()
        size = len(renderer.render(serialized_actors))
        API_COHORT_PERSON_BYTES_READ_FROM_POSTGRES_COUNTER.labels(team_id=team.pk).inc(size)

        return Response({"results": serialized_actors, "next": next_url, "previous": previous_url})

    @extend_schema(request=AddPersonsToStaticCohortRequestSerializer)
    @action(methods=["PATCH"], detail=True, required_scopes=["cohort:write"])
    def add_persons_to_static_cohort(self, request: request.Request, **kwargs):
        cohort: Cohort = self.get_object()
        if not cohort.is_static:
            raise ValidationError(
                "Can only add users to static cohorts. This cohort is dynamic, so its filters decide who is in it. "
                "Change the filters, or create a static cohort (`is_static: true`) and add the persons to that one.",
                code="cohort_not_static",
            )
        serializer = AddPersonsToStaticCohortRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        person_ids = [str(person_id) for person_id in serializer.validated_data["person_ids"]]
        uuids = validate_person_uuids_exist(self.team_id, person_ids)
        if len(uuids) == 0:
            raise ValidationError(
                "No valid users to add to cohort. None of the person_ids match a person in this project. "
                "Use person UUIDs from the persons table (for example `SELECT id FROM persons WHERE ...`). "
                "Distinct IDs do not match, even when they look like UUIDs.",
                code="no_matching_persons",
            )
        from posthog.tasks.calculate_cohort import _recount_static_cohort, schedule_static_cohort_count_refresh

        # save_state=False keeps is_calculating intact during an in-flight replace. Outside a replace, the count
        # is recounted before the call returns. During one, the replace's finalize sets it.
        # Guarding the count cleanup in finally ensures even a partial batch error refreshes the count without masking
        # the insert failure.
        try:
            cohort.insert_users_list_by_uuid(uuids, team_id=self.team_id, save_state=False)
            # Clear stale error state after a successful add when no population is running, so a failed static
            # cohort does not keep its error banner or block Workflows broadcasts.
            Cohort.objects.filter(pk=cohort.pk, team_id=self.team_id, is_calculating=False).update(errors_calculating=0)
        except StaticCohortQuorumLocked as err:
            raise StaticCohortReplacingUnavailable() from err
        finally:
            try:
                if cohort.refresh_replace_state():
                    schedule_static_cohort_count_refresh(team_id=self.team_id, cohort_id=cohort.id)
                else:
                    _recount_static_cohort(team_id=self.team_id, cohort_id=cohort.id)
            except Exception as err:
                logger.exception(
                    "add_persons_to_static_cohort_count_refresh_failed",
                    cohort_id=cohort.id,
                    team_id=self.team_id,
                )
                capture_exception(err, additional_properties={"cohort_id": cohort.id, "team_id": self.team_id})
        log_activity(
            organization_id=cast(UUIDT, self.organization_id),
            team_id=self.team_id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=str(cohort.id),
            scope="Cohort",
            activity="persons_added_manually",
            detail=Detail(changes=[Change(type="Cohort", action="changed")]),
        )
        return Response({"success": True}, status=200)

    @extend_schema(request=RemovePersonRequestSerializer)
    @action(methods=["PATCH"], detail=True, required_scopes=["cohort:write"])
    def remove_person_from_static_cohort(self, request: request.Request, **kwargs):
        cohort: Cohort = self.get_object()
        if not cohort.is_static:
            raise ValidationError("Can only remove users from static cohorts")
        person_id = request.data.get("person_id", None)
        if not person_id:
            raise ValidationError("person_id is required")
        if not isinstance(person_id, str):
            raise ValidationError("person_id must be a string")

        # Validate UUID format
        try:
            uuid.UUID(person_id)
        except ValueError:
            raise ValidationError("person_id must be a valid UUID")

        # Check if person exists and belongs to this team. Only person.uuid is used, so skip the
        # distinct-id fetch.
        with personhog_caller_tag("cohorts/remove-person"):
            person = get_person_by_uuid(team_id=self.team_id, uuid=person_id, distinct_id_limit=0)
        if person is None:
            raise NotFound("Person with this UUID does not exist in the cohort's team")
        person_uuid = person.uuid

        # Remove is idempotent - succeeds even if person wasn't in cohort (handles CH/PG sync issues)
        cohort.remove_user_by_uuid(str(person_uuid), team_id=self.team_id)

        log_activity(
            organization_id=cast(UUIDT, self.organization_id),
            team_id=self.team_id,
            user=cast(User, request.user),
            was_impersonated=is_impersonated(request),
            item_id=str(cohort.id),
            scope="Cohort",
            activity="person_removed_manually",
            detail=Detail(changes=[Change(type="Cohort", action="changed")]),
        )
        return Response({"success": True}, status=200)

    @extend_schema(operation_id="cohorts_all_activity_retrieve")
    @action(
        methods=["GET"],
        url_path="activity",
        detail=False,
        required_scopes=["activity_log:read"],
    )
    def all_activity(self, request: request.Request, **kwargs):
        page_params = parse_activity_page_params(request)

        activity_page = load_activity(
            scope="Cohort", team_id=self.team_id, limit=page_params.limit, page=page_params.page
        )

        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @extend_schema(
        parameters=[ActivityQueryParamsSerializer],
        responses={200: ActivityLogPaginatedResponseSerializer, 404: None},
    )
    @action(methods=["GET"], detail=True, required_scopes=["activity_log:read"])
    def activity(self, request: request.Request, **kwargs):
        page_params = parse_activity_page_params(request)

        item_id = kwargs["pk"]
        if not Cohort.objects.filter(id=item_id, team__project_id=self.project_id).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)

        activity_page = load_activity(
            scope="Cohort",
            team_id=self.team_id,
            item_ids=[str(item_id)],
            limit=page_params.limit,
            page=page_params.page,
        )
        return activity_page_response(activity_page, page_params.limit, page_params.page, request)

    @extend_schema(
        parameters=[CohortCalculationHistoryQuerySerializer],
        responses={200: CohortCalculationHistoryResponseSerializer},
    )
    @action(methods=["GET"], detail=True, required_scopes=["cohort:read"])
    def calculation_history(self, request: request.Request, **kwargs):
        query = CohortCalculationHistoryQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        limit: int = query.validated_data["limit"]
        offset: int = query.validated_data["offset"]

        cohort: Cohort = self.get_object()

        calculation_history = CohortCalculationHistory.objects.filter(cohort=cohort, team=self.team).order_by(
            "-started_at"
        )[offset : offset + limit]

        total_count = CohortCalculationHistory.objects.filter(cohort=cohort, team=self.team).count()

        serializer = CohortCalculationHistorySerializer(calculation_history, many=True)

        return Response(
            {
                "results": serializer.data,
                "count": total_count,
                "next": None if offset + limit >= total_count else f"?limit={limit}&offset={offset + limit}",
                "previous": None if offset == 0 else f"?limit={limit}&offset={max(0, offset - limit)}",
            }
        )

    @extend_schema(responses=CohortUsedInResponseSerializer)
    @action(methods=["GET"], detail=True, required_scopes=["cohort:read"])
    def used_in(self, request: request.Request, **kwargs) -> Response:
        cohort: Cohort = self.get_object()
        # Hide references the caller has been denied at the object level. Org admins see every
        # reference, because they can open every object.
        uac = self.user_access_control

        # Flags that are not archived sort first because they block a delete, and the page below
        # is truncated: a cohort behind more flags than the cap would otherwise report no blocker
        # while the deletion guard still refuses.
        all_flags_qs = _flags_with_cohort_filters(cohort)
        visible_flags_qs = uac.filter_queryset_by_access_level(all_flags_qs, include_all_if_admin=True)
        referencing_flags = _filter_flags_referencing_cohort(
            all_flags_qs.order_by("archived", "-active", "id"), cohort, stop_traversal_at_static=True
        )
        flags, hidden_flags = referencing_flags, 0
        if visible_flags_qs is not all_flags_qs:
            visible_flag_ids = set(
                visible_flags_qs.filter(id__in=[flag.id for flag in referencing_flags]).values_list("id", flat=True)
            )
            flags = [flag for flag in referencing_flags if flag.id in visible_flag_ids]
            hidden_flags = sum(1 for flag in referencing_flags if flag.id not in visible_flag_ids and not flag.archived)
        flags_data = [{"id": flag.id, "key": flag.key, "name": flag.name, "archived": flag.archived} for flag in flags]

        all_insights_qs = get_insights_using_cohort(cohort)
        insights_qs = uac.filter_queryset_by_access_level(all_insights_qs, include_all_if_admin=True)
        insights_page, insights_total = _truncate_used_in_queryset(
            insights_qs.values("id", "short_id", "name", "derived_name")
        )
        insights_data = [
            {
                "id": insight["id"],
                "short_id": insight["short_id"],
                "name": insight.get("name") or insight.get("derived_name") or "Unnamed",
            }
            for insight in insights_page
        ]

        all_cohorts_qs = get_cohorts_using_cohort(cohort)
        cohorts_qs = uac.filter_queryset_by_access_level(all_cohorts_qs, include_all_if_admin=True)
        cohorts_page, cohorts_total = _truncate_used_in_queryset(cohorts_qs.values("id", "name"))
        cohorts_data = [{"id": c["id"], "name": c["name"] or "Unnamed"} for c in cohorts_page]

        # Not access-filtered, unlike the blocks above: this mirrors the deletion guard, which
        # scans every environment in the project. Hiding one would show a blocker-free list to a
        # user whose delete is still refused.
        environments = get_environments_using_cohort_in_test_account_filters(cohort)
        environments_data = [{"id": team.id, "name": team.name} for team in environments]

        return Response(
            {
                "feature_flags": {
                    **_used_in_block(flags_data[:COHORT_USED_IN_PAGE_SIZE], len(flags_data)),
                    "hidden": hidden_flags,
                },
                "insights": {
                    **_used_in_block(insights_data, insights_total),
                    "hidden": _hidden_reference_count(all_insights_qs, insights_qs, insights_total),
                },
                "cohorts": {
                    **_used_in_block(cohorts_data, cohorts_total),
                    "hidden": _hidden_reference_count(all_cohorts_qs, cohorts_qs, cohorts_total),
                },
                "test_account_filters": _used_in_block(
                    environments_data[:COHORT_USED_IN_PAGE_SIZE], len(environments_data)
                ),
                "workflows": _workflows_block(request, uac, cohort),
                "experiments": _experiments_block(request, uac, cohort),
            }
        )

    @extend_schema(
        description="Active workflows that block deleting this cohort or editing it so it stops updating in real time.",
        responses=CohortUsedInWorkflowsBlockSerializer,
    )
    @action(methods=["GET"], detail=True, required_scopes=["cohort:read"])
    def blocking_workflows(self, request: request.Request, **kwargs) -> Response:
        cohort: Cohort = self.get_object()
        return Response(_workflows_block(request, self.user_access_control, cohort))

    @validated_request(
        request_serializer=CohortRealtimeRequestSerializer,
        responses={200: CohortSerializer},
        description="Turn real-time on or off for a cohort. Turning it on also turns it on for every real-time cohort "
        "it includes as criteria, and PostHog prepares them from past events before feature flags can target them. "
        "Turning it on for a cohort that is already on, and that nothing is preparing, asks PostHog to prepare it again.",
    )
    @action(methods=["POST"], detail=True, required_scopes=["cohort:write"])
    def realtime(self, request: ValidatedRequest, **kwargs) -> Response:
        cohort: Cohort = self.get_object()
        enabled: bool = request.validated_data["enabled"]
        if not is_realtime_cohort_flag_targeting_enabled(request, team=self.team):
            raise ValidationError(
                _realtime_unavailable_message(self.team.parent_team_id or self.team.id, turning_on=enabled),
                code="realtime_unavailable",
            )

        before = cohort.to_dict()
        retried = False
        if enabled:
            was_on = cohort.realtime_enabled
            try:
                turn_realtime_on(
                    cohort.team_id,
                    cohort.pk,
                    can_edit=_can_edit(self.user_access_control),
                    notify_user_id=request.user.id,
                )
                if was_on:
                    retried = bool(prepare_again(cohort.team_id, cohort.pk))
            except RealtimeLimitReached as error:
                _report_realtime_limit_reached(request, cohort, error, "switch")
                raise ValidationError(str(error), code=REALTIME_LIMIT_REACHED_ERROR_CODE) from error
            except RealtimeTurnOnRefused as error:
                raise ValidationError(str(error), code="realtime_refused") from error
        else:
            self._refuse_turning_off_a_cohort_that_is_read(request, cohort)
            turn_realtime_off(cohort.team_id, cohort.pk)

        cohort.refresh_from_db()
        changes = dict_changes_between("Cohort", previous=before, new=cohort.to_dict())
        if changes:
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team_id,
                user=cast(User, request.user),
                was_impersonated=is_impersonated(request),
                item_id=cohort.pk,
                scope="Cohort",
                activity="updated",
                detail=Detail(changes=changes, name=cohort.name),
            )
            report_user_action(
                cast(User, request.user),
                "cohort realtime enabled" if enabled else "cohort realtime disabled",
                {**cohort.get_analytics_metadata(), "cohort_id": cohort.pk},
                team=cohort.team,
                request=request,
            )
        if retried:
            report_user_action(
                cast(User, request.user),
                "cohort realtime retried",
                {**cohort.get_analytics_metadata(), "cohort_id": cohort.pk},
                team=cohort.team,
                request=request,
            )
        return Response(self.get_serializer(cohort).data)

    def _refuse_turning_off_a_cohort_that_is_read(self, request: Request, cohort: Cohort) -> None:
        # Flags, active workflows and cohorts that are on check this cohort's readiness stamps, which a turn-off clears,
        # so each of them would stop matching anyone without an error. Flags read a cohort with person criteria alone
        # straight off the person, so only event criteria block.
        if has_event_criteria(cohort):
            flags = get_flags_blocking_cohort_deletion(cohort)
            if flags:
                names = _flag_names_suffix(request, self.user_access_control, flags)
                self._refuse_turning_off(
                    request,
                    cohort,
                    "feature_flags",
                    f"This cohort is used in {len(flags)} feature flag(s){names}. Remove the cohort from these flags, "
                    "or archive the flags, before turning real-time off.",
                )

        workflows = _workflows_relying_on_cohort(cohort)
        if workflows:
            names = _workflow_names_suffix(request, self.user_access_control, cohort.team_id, workflows)
            self._refuse_turning_off(
                request,
                cohort,
                "workflows",
                f"This cohort is used in {len(workflows)} active workflow(s){names}. Remove the cohort from these "
                "workflows before turning real-time off.",
                code=COHORT_USED_BY_WORKFLOWS_ERROR_CODE,
            )

        # Turning a cohort on turns on everything it includes, so a direct parent that is on is the only one to check.
        # A parent that became static or daily keeps its switch, but nothing reads realtime membership through it.
        parents = get_cohorts_using_cohort(cohort).filter(
            realtime_enabled_at__isnull=False, is_static=False, cohort_type=CohortType.REALTIME
        )
        count = parents.count()
        if count:
            visible = self.user_access_control.filter_queryset_by_access_level(parents, include_all_if_admin=True)
            names = _names_suffix([parent.name or "Unnamed" for parent in visible[:5]], count)
            self._refuse_turning_off(
                request,
                cohort,
                "cohorts",
                f"Real-time is on for {count} cohort(s) that include this cohort as criteria{names}. "
                "Turn real-time off for those cohorts first.",
            )

    def _refuse_turning_off(
        self, request: Request, cohort: Cohort, blocked_by: str, message: str, code: str | None = None
    ) -> NoReturn:
        report_user_action(
            cast(User, request.user),
            "cohort realtime disable blocked",
            {**cohort.get_analytics_metadata(), "blocked_by": blocked_by},
            team=cohort.team,
            request=request,
        )
        raise ValidationError(message, code=code)

    def perform_create(self, serializer):
        serializer.save()
        instance = cast(Cohort, serializer.instance)

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team_id,
            user=serializer.context["request"].user,
            was_impersonated=is_impersonated(serializer.context["request"]),
            item_id=instance.id,
            scope="Cohort",
            activity="created",
            detail=Detail(name=instance.name),
        )

    def perform_update(self, serializer):
        instance = cast(Cohort, serializer.instance)
        instance_id = instance.id

        try:
            # Using to_dict() here serializer.save() was changing the instance in memory,
            # so we need to get the before state in a "detached" manner that won't be
            # affected by the serializer.save() call.
            # nosemgrep: idor-lookup-without-team (ID from already team-scoped instance)
            before_update = Cohort.objects.get(pk=instance_id).to_dict()
        except Cohort.DoesNotExist:
            before_update = {}

        serializer.save()

        changes = dict_changes_between("Cohort", previous=before_update, new=instance.to_dict())
        activity = "updated"
        deleted_change = next((change for change in changes if change.field == "deleted"), None)
        if deleted_change:
            if bool(deleted_change.after):
                activity = "deleted"
            elif bool(deleted_change.before):
                activity = "restored"

        log_activity(
            organization_id=self.organization.id,
            team_id=self.team_id,
            user=serializer.context["request"].user,
            was_impersonated=is_impersonated(serializer.context["request"]),
            item_id=instance_id,
            scope="Cohort",
            activity=activity,
            detail=Detail(changes=changes, name=instance.name),
        )


class LegacyCohortViewSet(CohortViewSet):
    param_derived_from_user_current_team = "team_id"


def will_create_loops(cohort: Cohort) -> bool:
    # Loops can only be formed when trying to update a Cohort, not when creating one
    project_id = cohort.team.project_id

    # We can model this as a directed graph, where each node is a Cohort and each edge is a reference to another Cohort
    # There's a loop only if there's a cycle in the directed graph. The "directed" bit is important.
    # For example, if Cohort A exists, and Cohort B references Cohort A, and Cohort C references both Cohort A & B
    # then, there's no cycle, because we can compute cohort A, using which we can compute cohort B, using which we can compute cohort C.

    # However, if cohort A depended on Cohort C, then we'd have a cycle, because we can't compute Cohort A without computing Cohort C, and on & on.

    # For a good explainer of this algorithm, see: https://www.geeksforgeeks.org/detect-cycle-in-a-graph/

    def dfs_loop_helper(current_cohort: Cohort, seen_cohorts, cohorts_on_path):
        seen_cohorts.add(current_cohort.pk)
        cohorts_on_path.add(current_cohort.pk)

        for property in current_cohort.properties.flat:
            if property.type == "cohort":
                if property.value in cohorts_on_path:
                    return True
                elif property.value not in seen_cohorts:
                    try:
                        nested_cohort = Cohort.objects.get(
                            pk=cast(str | int, property.value), team__project_id=project_id
                        )
                    except Cohort.DoesNotExist:
                        raise ValidationError("Invalid Cohort ID in filter")

                    if dfs_loop_helper(nested_cohort, seen_cohorts, cohorts_on_path):
                        return True

        cohorts_on_path.remove(current_cohort.pk)
        return False

    return dfs_loop_helper(cohort, set(), set())


# Number of attempts per page when calling the batch evaluation endpoint, including the
# first try. Only transient failures (connection errors, timeouts, 5xx) are retried.
BATCH_FLAG_EVALUATION_PAGE_ATTEMPTS = 3
BATCH_FLAG_EVALUATION_RETRY_BACKOFF_SECONDS = 2.0

COHORT_FLAG_GENERATION_COMPLETED_COUNTER = Counter(
    "cohort_flag_generation_completed_total",
    "Cohort generations from a feature flag that finished, by outcome",
    ["outcome"],  # "success" or a CohortErrorCode value
)

COHORT_FLAG_GENERATION_DURATION_SECONDS = Histogram(
    "cohort_flag_generation_duration_seconds",
    "Duration of cohort generation from a feature flag in seconds",
    ["outcome"],
    buckets=[1, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, 7200, 14400],
)

COHORT_FLAG_GENERATION_PAGE_RETRIES_COUNTER = Counter(
    "cohort_flag_generation_page_retries_total",
    "Transient batch flag evaluation page failures that were retried against the flags service",
)

COHORT_FLAG_GENERATION_EVAL_ERRORS_COUNTER = Counter(
    "cohort_flag_generation_eval_errors_total",
    "Per-person evaluation errors reported by the flags service during cohort generation",
)


class PersonFlagEvaluationError(Exception):
    """The flags service failed to evaluate the flag for some persons. The cohort keeps the persons that matched."""


def _batch_evaluate_flag_page_with_retries(
    *,
    team_id: int,
    project_id: int,
    flag_key: str,
    expected_version: int,
    expected_property_matching_version: int,
    expected_null_counts_as_not_set: bool,
    cursor: int,
    limit: int,
) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(BATCH_FLAG_EVALUATION_PAGE_ATTEMPTS):
        if attempt > 0:
            COHORT_FLAG_GENERATION_PAGE_RETRIES_COUNTER.inc()
            time.sleep(BATCH_FLAG_EVALUATION_RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1)))
        try:
            return batch_evaluate_flag_for_team(
                team_id=team_id,
                project_id=project_id,
                flag_key=flag_key,
                expected_version=expected_version,
                expected_property_matching_version=expected_property_matching_version,
                expected_null_counts_as_not_set=expected_null_counts_as_not_set,
                cursor=cursor,
                limit=limit,
            )
        except (FlagVersionConflictError, PropertyMatchingVersionConflictError):
            # Permanent: the pinned evaluation inputs changed; retrying the same page cannot help.
            raise
        except requests.RequestException as err:
            if (
                isinstance(err, requests.HTTPError)
                and err.response is not None
                and 400 <= err.response.status_code < 500
            ):
                # Permanent client errors (bad request, missing flag, auth misconfiguration).
                raise
            last_error = err
            logger.warning(
                "cohort_from_feature_flag_page_retry",
                team_id=team_id,
                flag_key=flag_key,
                cursor=cursor,
                attempt=attempt + 1,
                error=str(err),
            )
    assert last_error is not None
    raise last_error


def get_cohort_actors_for_feature_flag(cohort_id: int, flag: str, team_id: int, batchsize: int = 1_000) -> None:
    """
    Populate a static cohort with the persons matched by a feature flag.

    Evaluation happens in the Rust feature-flags service (the same code path as live
    /flags evaluation) via its internal cursor-paged batch endpoint; this task only
    orchestrates paging and inserts the matched person UUIDs into the cohort.
    """
    # Flag and cohort lookups are deliberately project-scoped (team__project_id), matching
    # how flags resolve everywhere else. Multi-team projects ("environments") are
    # deprecated, so a project has exactly one team and this cannot cross team boundaries.
    project_id = Team.objects.only("project_id").get(pk=team_id).project_id
    cohort = Cohort.objects.get(pk=cohort_id, team__project_id=project_id)
    # The enqueue site set is_calculating=True before dispatching, so every exit has to
    # clear it. On the guard paths there is nothing to evaluate, so finalize as a clean
    # no-op run rather than leaving the cohort stuck "calculating" with no record of why.
    try:
        feature_flag = FeatureFlag.objects.get(team__project_id=project_id, key=flag)
    except FeatureFlag.DoesNotExist:
        cohort._safe_save_cohort_state(team_id=team_id, processing_error=None)
        return

    if not feature_flag.active:
        cohort._safe_save_cohort_state(team_id=team_id, processing_error=None)
        return

    try:
        aggregates_by_group = feature_flag.aggregation_group_type_index is not None
    except ConfigFormatError:
        cohort._safe_save_cohort_state(
            team_id=team_id, processing_error="This flag uses a configuration format that cannot populate a cohort."
        )
        return

    if aggregates_by_group:
        cohort._safe_save_cohort_state(team_id=team_id, processing_error=None)
        return

    # Pin the flag definition for the whole run: every page sends this version and the
    # service refuses to evaluate under any other, so a run can never mix two
    # definitions of the flag. Nullable versions coerce to 0 on both sides.
    expected_version = feature_flag.version or 0
    pinned_settings = load_cached_flag_settings([team_id])[team_id]
    expected_property_matching_version = pinned_settings["property_matching_version"]
    expected_null_counts_as_not_set = pinned_settings["null_counts_as_not_set"]

    started_at = timezone.now()
    start_monotonic = time.monotonic()
    eval_errors_count = 0
    # The stuck-cohort sweep measures a run that has an open history row from the row's start. Without that row, the
    # sweep measures the run from created_at. That measure also counts the time that the task waited in the queue. A
    # failed insert must not stop the population. Django then keeps the row unsaved. The save of the outcome inserts it.
    history = CohortCalculationHistory(
        team_id=team_id, cohort=cohort, filters=cohort.filters or {}, started_at=started_at
    )
    try:
        history.save()
    except Exception as err:
        logger.warning(
            "cohort_from_feature_flag_history_open_failed",
            cohort_id=cohort_id,
            team_id=team_id,
            flag_key=feature_flag.key,
            exc_info=True,
        )
        capture_exception(err, additional_properties={"cohort_id": cohort_id, "team_id": team_id})
    try:
        uuids_to_add_to_cohort: list[str] = []
        cursor = 0
        while True:
            page = _batch_evaluate_flag_page_with_retries(
                team_id=team_id,
                project_id=project_id,
                flag_key=feature_flag.key,
                expected_version=expected_version,
                expected_property_matching_version=expected_property_matching_version,
                expected_null_counts_as_not_set=expected_null_counts_as_not_set,
                cursor=cursor,
                limit=batchsize,
            )
            uuids_to_add_to_cohort.extend(page["matched_person_uuids"])
            page_errors_count = page.get("errors_count") or 0
            if page_errors_count:
                COHORT_FLAG_GENERATION_EVAL_ERRORS_COUNTER.inc(page_errors_count)
            eval_errors_count += page_errors_count

            next_cursor = page["next_cursor"]
            # save_state=False keeps the cohort calculating until this function saves the result
            # of the whole run. A caller that polls the cohort never sees a partial member list as
            # a finished one. save_state=False also re-raises an insert failure, so the except below
            # records the run as failed.
            if len(uuids_to_add_to_cohort) >= batchsize or next_cursor is None:
                cohort.insert_users_list_by_uuid(
                    uuids_to_add_to_cohort, batchsize=batchsize, team_id=team_id, save_state=False
                )
                uuids_to_add_to_cohort = []

            if next_cursor is None:
                break
            if next_cursor <= cursor:
                raise RuntimeError(f"Batch flag evaluation cursor did not advance (got {next_cursor} after {cursor})")
            cursor = next_cursor

        # The cohort keeps the persons that matched. The run still fails, because a person whose
        # evaluation failed may match the flag and is missing from the cohort.
        if eval_errors_count:
            raise PersonFlagEvaluationError(f"Flag evaluation failed for {eval_errors_count} persons")

        cohort._refresh_count(team_id=team_id)
        cohort._safe_save_cohort_state(team_id=team_id, processing_error=None)
        COHORT_FLAG_GENERATION_COMPLETED_COUNTER.labels(outcome="success").inc()
        COHORT_FLAG_GENERATION_DURATION_SECONDS.labels(outcome="success").observe(time.monotonic() - start_monotonic)
    # BaseException, so that an interruption raised into the task (SystemExit) also clears is_calculating.
    # A prefork child that receives SIGTERM or SIGKILL exits without running this handler.
    except BaseException as err:
        logger.exception(
            "cohort_from_feature_flag_failed",
            cohort_id=cohort_id,
            team_id=team_id,
            flag_key=feature_flag.key,
            eval_errors_count=eval_errors_count,
            error=str(err),
        )
        capture_exception(err, additional_properties={"cohort_id": cohort_id, "team_id": team_id})
        match err:
            case FlagVersionConflictError() | PropertyMatchingVersionConflictError():
                error_code = CohortErrorCode.FLAG_CHANGED
            case PersonFlagEvaluationError():
                error_code = CohortErrorCode.FLAG_EVALUATION_FAILED
            case _:
                error_code = CohortErrorCode.UNKNOWN
        COHORT_FLAG_GENERATION_COMPLETED_COUNTER.labels(outcome=error_code.value).inc()
        COHORT_FLAG_GENERATION_DURATION_SECONDS.labels(outcome=error_code.value).observe(
            time.monotonic() - start_monotonic
        )
        # Finalize cohort state before writing the history row. _refresh_count and
        # _safe_save_cohort_state swallow their own failures, so if the history insert ran first
        # and raised, the cohort would stay is_calculating=True with no Celery retry to recover it
        # (max_retries=0). Worst case in this order is a finalized cohort missing a
        # history row, rather than one stuck calculating forever.
        cohort._refresh_count(team_id=team_id)
        cohort._safe_save_cohort_state(team_id=team_id, processing_error=err)
        # The history `error` field is user-visible via the calculation history API, so
        # store the friendly message; raw exception details (internal URLs, instance
        # config) stay in logs and error tracking only. This path only ever populates a
        # static cohort, and nothing re-runs one, so the message must not ask for that.
        history.finished_at = timezone.now()
        history.error = get_friendly_error_message(error_code, will_retry=False)
        history.error_code = error_code
        history.save()
        raise

    # The save above finalized cohort state, including the recomputed count. Recording the run
    # here as well keeps every static population path writing one history row per attempt, so a
    # flag-backed cohort's calculation history is not just its failures. The write stays outside
    # the block above: the population is already committed, so a failure to record it must not
    # report a finished run as a failed one.
    try:
        history.finished_at = timezone.now()
        history.count = cohort.count
        # The full save also clears an INTERRUPTED stamp that the stuck-cohort sweep or a CSV upload wrote while this
        # run was alive.
        history.save()
    except Exception as err:
        logger.warning(
            "cohort_from_feature_flag_history_write_failed",
            cohort_id=cohort_id,
            team_id=team_id,
            flag_key=feature_flag.key,
            exc_info=True,
        )
        capture_exception(err, additional_properties={"cohort_id": cohort_id, "team_id": team_id})
