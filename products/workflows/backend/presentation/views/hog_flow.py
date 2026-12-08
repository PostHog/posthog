import re
import json
import uuid as uuid_mod
import hashlib
import dataclasses
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, Final, NamedTuple, Optional, TypeVar, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db import models, transaction
from django.db.models import QuerySet
from django.http import Http404, HttpResponse
from django.utils import timezone as django_timezone

import requests
import structlog
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
)
from prometheus_client import Counter
from rest_framework import exceptions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer

from posthog.schema import ProductKey

from posthog.hogql import ast
from posthog.hogql.compiler.bytecode import create_bytecode
from posthog.hogql.context import HogQLContext
from posthog.hogql.parser import parse_expr

from posthog.api.app_metrics2 import (
    AppMetricResponseSerializer,
    AppMetricsMixin,
    AppMetricsRequestSerializer,
    AppMetricsTotalsResponseSerializer,
    fetch_app_metric_totals_by_source,
    fetch_app_metrics_trends,
)
from posthog.api.cdp_permissions import CDPPropertyAccessPermission
from posthog.api.documentation import _FallbackSerializer
from posthog.api.fields import LengthFirstListField
from posthog.api.log_entries import LogEntryMixin
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.pagination import FacadeLimitOffsetPagination, facade_page_response
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.tagged_item import (
    BulkUpdateTagsUUIDRequestSerializer,
    BulkUpdateTagsUUIDResponseSerializer,
    TaggedItemViewSetMixin,
)
from posthog.api.utils import MAX_LISTED_IDS, parse_id_list
from posthog.auth import InternalAPIAuthentication
from posthog.clickhouse.query_tagging import Feature, tag_queries
from posthog.dataclasses import frozen
from posthog.event_usage import AGENT_EVENT_SOURCES, EventSource, get_event_source, report_user_action
from posthog.exceptions import InsufficientScope
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.paging import Page, PageRequest
from posthog.permissions import (
    AccessControlPermission,
    filter_visible_project_objects,
    get_authenticator_scoped_team_ids,
    get_authenticator_scopes,
    is_service_auth,
)
from posthog.ph_client import feature_enabled_or_false
from posthog.plugins.plugin_server_api import (
    WORKFLOWS_MANUAL_RUN_JWT_PURPOSE,
    cancel_hog_flow_batch_job,
    cancel_hog_flow_invocations,
    create_hog_flow_invocation_test,
    create_hog_flow_manual_invocation,
    create_hog_flow_scheduled_invocation,
    get_hog_flow_in_flight_count,
    rerun_hog_invocations,
)
from posthog.scopes.checks import scopes_not_covered
from posthog.synthetic_user import SyntheticUser
from posthog.utils import absolute_uri, relative_date_parse_with_delta_mapping
from posthog.uuidt import UUIDT

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.presentation.access_control import (
    AccessControlViewSetMixin,
    UserAccessControlSerializerMixin,
)
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.cdp.backend.presentation.hog_functions import (
    COHORT_NOT_READY_CODE,
    DATA_WAREHOUSE_SOURCES,
    FLAG_GATED_TEMPLATE_IDS,
    compile_filters_expr,
    filter_action_ids,
    filter_cohort_ids,
    gated_template_enabled,
    is_property_group,
    validate_realtime_cohorts,
)
from products.cdp.backend.presentation.hog_invocations.cancel import (
    HogInvocationCancelRequestSerializer,
    HogInvocationCancelResponseSerializer,
)
from products.cdp.backend.presentation.hog_invocations.rerun import (
    HogInvocationRerunRequestSerializer,
    HogInvocationRerunResponseSerializer,
)
from products.cdp.backend.presentation.hog_invocations.results import (
    HogInvocationResultDetailSerializer,
    HogInvocationResultsCountSerializer,
    HogInvocationResultSerializer,
    HogInvocationResultsFiltersSerializer,
    HogInvocationResultsRequestSerializer,
    fetch_hog_invocation_result,
    fetch_hog_invocation_results,
    fetch_hog_invocation_results_count,
    tag_invocation_results_query,
)
from products.cdp.backend.presentation.serializers import (
    LIQUID_VALIDATION_SAVE_BUDGET_SECONDS,
    HogFunctionFiltersSerializer,
    InputsSchemaSerializer,
    InputsSerializer,
    liquid_template_errors,
    reject_new_non_email_senders,
    require_viewer_access_to_added_actions,
)
from products.cohorts.backend.facade.api import get_cohort_ref
from products.messaging.backend.facade.api import (
    edit_document_email,
    email_document_size_problem,
    has_email_document,
    render_document_email,
)
from products.messaging.backend.facade.categories import MessageCategoryMissing, get_category
from products.messaging.backend.facade.contracts import MarketingTemplate, TemplateNotSendable
from products.messaging.backend.facade.templates import (
    MessageTemplateMissing,
    TemplateTestCategory,
    get_template_test_category,
)
from products.messaging.backend.presentation.views.serializers import DesignOperationSerializer
from products.notifications.backend.facade.api import publish_resource_edited, publish_resources_edited
from products.replay_vision.backend.facade.api import parse_workflow_scan_setup, workflow_scan_editor_error
from products.replay_vision.backend.facade.contracts import ObservationRequestRejected
from products.tasks.backend.facade.api import list_workflow_last_runs
from products.tasks.backend.facade.contracts import WorkflowLastRunDTO
from products.tasks.backend.facade.model_catalogue import product_model_choices
from products.tasks.backend.facade.run_config import get_reasoning_effort_error
from products.tasks.backend.facade.workflow_tasks import (
    WorkflowTaskConnectorsInvalid,
    WorkflowTaskSandboxEnvironmentInvalid,
    WorkflowTaskSkillsInvalid,
    resolve_connectors,
    validate_sandbox_environment,
    validate_skill_names,
)
from products.workflows.backend.facade.ab_tests import (
    AB_TEST_ACTION_TYPE,
    AB_TEST_DEFAULT_GOAL_WINDOW,
    ab_tests_enabled,
    refuse_empty_conversion_goal,
    validate_ab_test_flow,
    validate_ab_test_step,
)
from products.workflows.backend.facade.activity import (
    bulk_delete_archived_workflows,
    log_workflow_activity,
    log_workflow_batch_run_activity,
    log_workflow_schedule_activity,
    log_workflow_test_run,
    record_workflow_test_run_origins,
    resume_workflow_email_sending,
)
from products.workflows.backend.facade.api import (
    flow_ids_with_active_schedule,
    is_utm_apply_eligible,
    load_team_utm_defaults,
    pick_default_email_sender,
    plan_flow_utm_update,
    release_edited_email_utm_keys,
    seed_new_email_steps_with_utm_defaults,
)
from products.workflows.backend.facade.batch_jobs import (
    batch_run_may_send_after_failed_dispatch,
    create_batch_job,
    get_audience_snapshot_page,
    get_batch_job,
    list_batch_jobs,
    rate_limit_change_unpaces_batch,
    request_audience_snapshot,
    set_batch_job_status,
)
from products.workflows.backend.facade.blast_radius import (
    SUPPORTED_DEDUPE_KEYS,
    audience_sizing_data_scopes,
    get_account_audience_ids_page,
    get_account_audience_size,
    get_account_group_type_name,
    get_audience_size,
    is_account_audience,
    parse_account_audience_filters,
    reject_launch_reading_restricted_properties,
    reject_unusable_audience_conditions,
)
from products.workflows.backend.facade.broadcast_conversion import (
    BROADCAST_CONVERSION_CANDIDATE_LIMIT,
    convert_workflow_to_broadcast,
    list_broadcast_conversion_candidates,
)
from products.workflows.backend.facade.content import DRAFT_CONTENT_FIELDS, deep_merge, snapshot_content
from products.workflows.backend.facade.contracts import (
    BroadcastLocked,
    EmailDesignRenderFailed,
    EmailDesignRenderingNotConfigured,
    StaffPausedError,
    TeamUtmDefaults,
    UtmDefaultsWriteResult,
    Workflow,
    WorkflowAccessDenied,
    WorkflowActor,
    WorkflowArchived,
    WorkflowBatchJobNotFound,
    WorkflowDraftChanged,
    WorkflowDraftExists,
    WorkflowEditState,
    WorkflowHasNoDraft,
    WorkflowListFiltersInvalid,
    WorkflowListQuery,
    WorkflowNotFound,
    WorkflowProposalConflicts,
    WorkflowProposalNotFound,
    WorkflowProposalRecord,
    WorkflowProposalResolved,
    WorkflowRef,
    WorkflowRevisionNotFound,
    WorkflowSchedule,
    WorkflowScheduleNotFound,
    WorkflowStale,
    WorkflowWriteResult,
)
from products.workflows.backend.facade.email_design import (
    apply_email_design_operations,
    get_email_template_content,
    render_email_design_html,
)
from products.workflows.backend.facade.email_health import (
    email_domain_sharers,
    email_infrastructure_health_enabled,
    email_step_sender_ids,
    fetch_aws_tenant_reputation,
    fetch_email_infrastructure_health,
    fetch_email_totals_by_source,
    fetch_isp_metrics,
    fold_email_totals,
    get_email_sending_state,
    pause_requires_staff,
    team_email_sending_allowance,
    unusable_email_steps,
    verified_email_domains,
)
from products.workflows.backend.facade.enums import (
    HogFlowABTestMetric,
    HogFlowBatchJobAudienceStatus,
    HogFlowBatchJobState,
    HogFlowExitCondition,
    HogFlowOriginProduct,
    HogFlowScheduleStatus,
    HogFlowState,
    HogFlowWarningCode,
    MessageChannel,
    RealtimeAudienceCohortState,
    WorkflowKind,
    WorkflowProposalStatus,
)
from products.workflows.backend.facade.message_assets import fetch_message_asset_html, fetch_message_assets
from products.workflows.backend.facade.models import HogFlow
from products.workflows.backend.facade.proposals import (
    HOG_FLOW_VERSION_APP_SOURCE,
    PROPOSAL_MERGE_BY_ID_FIELDS,
    absolute_window,
    approve_proposal,
    as_the_serializer_stores_it,
    conversion_evidence_error,
    conversion_sample_error,
    create_proposal,
    get_proposal,
    get_proposal_by_source_id,
    is_optimization_enabled,
    list_proposals,
    lock_proposal,
    merge_proposal_content,
    notify_proposal_filed,
    proposal_conflicts,
    proposal_outcome,
    resolve_proposal,
    set_optimization_enabled,
    target_metric_in,
    version_outcome,
)
from products.workflows.backend.facade.revisions import get_revision, list_revisions, restore_revision
from products.workflows.backend.facade.sandbox_email import (
    INVALID_ACTION_ID,
    SANDBOX_EMAIL_ACTION_TYPE,
    SandboxSenderUnavailable,
    can_default_to_sandbox,
    check_sandbox_sender_available,
    deliverable_own_sender_ids,
    has_sandbox_sender,
    has_verified_own_sender,
    is_sensitive,
    own_only_settings,
    provision_sandbox_sender,
    provision_sandbox_sender_if_available,
    require_sandbox_runtime,
    sandbox_adoption_enabled,
    to_own_email_action,
    to_sandbox_action,
    valid_sandbox_action_id,
    validate_sandbox_email_action,
    verified_own_sender_ids,
    written_in_liquid,
)
from products.workflows.backend.facade.schedules import (
    compute_next_occurrences,
    create_schedule,
    delete_schedule,
    get_schedule,
    list_schedules,
    process_due_schedules,
    update_schedule,
    validate_rrule,
)
from products.workflows.backend.facade.secrets import (
    TemplateCache,
    mask_workflow_fields,
    merge_secret_maps,
    plaintext_secret_map,
    recover_or_drop_masked_inputs,
    rehydrate_flow_secrets,
    secret_keys_for_action,
    strip_content_secrets,
)
from products.workflows.backend.facade.send_calendar import SEND_CALENDAR_MAX_RANGE_DAYS, list_send_calendar_flows
from products.workflows.backend.facade.suggestions_scout import (
    PROPOSAL_WRITE_SCOPE,
    suggestions_sample,
    suggestions_scout_refusal,
    suggestions_scout_schedule,
    suggestions_scout_status,
    sync_suggestions_scout,
)
from products.workflows.backend.facade.tasks import schedule_batch_run_settle
from products.workflows.backend.facade.templates import get_function_template_schema
from products.workflows.backend.facade.validation import (
    DURATION_PATTERN,
    duration_cap_error,
    duration_error,
    duration_minutes,
    exceeds_unit_cap,
    find_behavioral_cohort_name,
    find_clock_function,
    find_group_field,
    find_realtime_behavioral_cohort,
    is_duration,
    is_signed_duration,
    realtime_audience_cohort,
    realtime_cohort_cant_finish_error,
)
from products.workflows.backend.facade.workflow_classification import (
    STEP_TYPE_TEMPLATE_IDS,
    channels_of,
    kind_of,
    lifecycle_event_properties,
)
from products.workflows.backend.facade.workflows import (
    ADD_TO_STATIC_COHORT_TEMPLATE_ID,
    ALL_MARKETING_CATEGORY_ID,
    BILLABLE_ACTION_TYPES,
    BROADCAST_STATUSES,
    COHORT_TRIGGER_TRANSITIONS,
    OPT_OUT_OF_MESSAGES_TEMPLATE_ID,
    PERSON_DEPENDENT_ACTION_TYPES,
    ROW_SCOPED_TRIGGER_TYPES,
    SUPPORTED_ACTION_TYPES,
    WORKFLOW_FIELD_FILTER_PARAMS,
    WORKFLOW_SAFE_INTERNAL_EVENTS,
    WORKFLOW_TYPES,
    exit_condition_that_runs,
    get_team_workflow_edit_state,
    get_workflow,
    get_workflow_edit_state,
    get_workflow_ref,
    list_workflows,
    literal_opt_out_category_id,
    literal_static_cohort_id,
    opt_out_category_ids,
    static_cohort_ids,
    workflow_from_fields,
    workflow_publish_impact,
)
from products.workflows.backend.facade.writes import (
    apply_email_utm_defaults,
    create_workflow,
    defer_hog_flow_reloads,
    destroy_workflow,
    discard_draft,
    edit_workflow_content,
    publish_confirm_value,
    publish_draft,
    publish_moves_to_sandbox_sender,
    save_validated_workflow,
    trigger_has_audience,
    update_workflow,
)
from products.workflows.backend.presentation.views.graph_operations import apply_graph_operations
from products.workflows.backend.presentation.views.graph_validation import validate_graph
from products.workflows.backend.presentation.views.hog_flow_batch_job import (
    BATCH_RUN_STATUS_HELP_TEXT,
    HogFlowBatchJobCancelResponseSerializer,
    HogFlowBatchJobSerializer,
)
from products.workflows.backend.presentation.views.hog_flow_fields import (
    HOG_FLOW_VARIABLES_MAX_BYTES,
    HogFlowActionTypeField,
    HogFlowConditionFiltersSerializer,
    HogFlowFiltersSerializer,
    HogFlowMaskingSerializer,
    HogFlowVariableSerializer,
)
from products.workflows.backend.presentation.views.message_assets import (
    MessageAssetContentRequestSerializer,
    MessageAssetSerializer,
    MessageAssetsRequestSerializer,
)
from products.workflows.backend.presentation.views.workflow_classifications import (
    WorkflowClassificationRequestSerializer,
)

logger = structlog.get_logger(__name__)

_LookupResult = TypeVar("_LookupResult", Workflow, WorkflowRef, WorkflowEditState)


# Compiled from the author's filters rather than written by them, and only present once a condition has
# been through validation. Comparing them would make an unchanged condition look edited.
_DERIVED_FILTER_KEYS = ("bytecode", "bytecode_error", "bytecode_contract", "source")

WORKFLOWS_COHORT_CONDITIONS_FLAG = "workflows-cohort-conditions"
WORKFLOWS_CONDITION_FILTER_GROUPS_FLAG = "workflows-condition-filter-groups"


def _workflows_flag_rolled_out(flag: str, user: Any, organization_id: str) -> bool:
    try:
        return feature_enabled_or_false(
            flag,
            user.distinct_id,
            groups={"organization": organization_id},
            group_properties={"organization": {"id": organization_id}},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        return False


def cohort_conditions_rolled_out(user: Any, organization_id: str) -> bool:
    return _workflows_flag_rolled_out(WORKFLOWS_COHORT_CONDITIONS_FLAG, user, organization_id)


LISTED_ORIGIN_PRODUCTS: list[str] = [
    origin for origin in HogFlowOriginProduct.values if origin != HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS
]


def _authored_condition(condition: Optional[dict]) -> Optional[dict]:
    """The parts of a wait condition a person actually wrote, with compiler output dropped."""
    if not isinstance(condition, dict):
        return condition
    filters = condition.get("filters")
    if not isinstance(filters, dict):
        return condition
    return {
        **condition,
        "filters": {key: value for key, value in filters.items() if key not in _DERIVED_FILTER_KEYS},
    }


def _wait_condition_already_stored(action: dict, context: dict) -> bool:
    """
    True when this wait's condition matches the one already persisted for the same action.

    The gate exists to stop *new* clock-based waits, not to make an existing workflow un-editable.
    Every strict save re-validates the whole actions array, so without this an unrelated edit to an
    active flow would be refused over a condition that was already accepted.
    """
    stored = context.get("stored_wait_conditions")
    if not stored:
        return False
    action_id = action.get("id")
    if action_id not in stored:
        return False
    return _authored_condition(stored[action_id]) == _authored_condition((action.get("config") or {}).get("condition"))


def _branch_delay_duration_already_stored(action: dict, context: dict) -> bool:
    """
    True when this branch resends the delay_duration already persisted for the same action.

    The field does nothing on a branch, but it was accepted before the gate existed and the builder
    renders no control for it. Without this, a flow that already stores one could not be published,
    enabled or resumed, and no one could remove the value that blocks it. Changing it is still
    refused, so the gate keeps policing every new write.
    """
    stored = context.get("stored_branch_delay_durations")
    if not stored:
        return False
    action_id = action.get("id")
    if action_id not in stored:
        return False
    return stored[action_id] == (action.get("config") or {}).get("delay_duration")


def _stored_durations(instance: Optional[WorkflowEditState]) -> dict[str, dict[str, Any]]:
    """
    The durations a flow's steps use, as {action id: {field: value}}, for the cap check to let through.

    Any status counts, so a disabled flow with a legacy over-cap value can be enabled again. That is
    safe because every save runs the cap check, lenient drafts included. A field the stored step does
    not use does not count, because nothing ever checked it: a fixed delay ignores its
    max_delay_duration, and a delay_until step ignores its delay_duration.
    """
    if instance is None:
        return {}
    stored: dict[str, dict[str, Any]] = {}
    for step in instance.actions or []:
        if not isinstance(step, dict) or not step.get("id"):
            continue
        config = step.get("config") or {}
        if step.get("type") == "wait_until_condition":
            field = "max_wait_duration"
        elif step.get("type") == "delay":
            field = "max_delay_duration" if config.get("delay_until") else "delay_duration"
        else:
            continue
        stored[step["id"]] = {field: config.get(field)}
    return stored


def _reject_over_cap_duration(action: dict, field: str, context: dict) -> None:
    """
    Refuse a duration the executor would clamp, such as '400d' running as 365 days.

    A value the flow already stores is let through, like the other gates here, so an unrelated edit
    to a flow that holds one is not refused. Changing the value is still checked.
    """
    value = (action.get("config") or {}).get(field)
    if not exceeds_unit_cap(field, value):
        return
    if context.get("stored_durations", {}).get(action.get("id"), {}).get(field) == value:
        return
    raise serializers.ValidationError({"config": duration_cap_error(field)})


def _branch_condition_already_stored(
    action: dict, condition: dict, context: dict, stored_key: str = "stored_branch_conditions"
) -> bool:
    """
    True when this conditional_branch condition matches one already persisted for the same action.

    Mirrors _wait_condition_already_stored: the cohort-conditions and filter-groups flags police new
    adoption, not edits around an accepted condition. Without this, a flag dial-down (or an internal
    re-save, which has no request to evaluate the flag against) would fail compilation of an active
    flow's unchanged conditions.
    """
    stored = context.get(stored_key)
    if not stored:
        return False
    action_id = action.get("id")
    if action_id not in stored:
        return False
    return _authored_condition(condition) in stored[action_id]


def _actions_reference_cohorts(actions: Any) -> bool:
    """True when a conditional_branch condition in these actions can compile to a cohort membership check."""
    if not isinstance(actions, list):
        return False
    for flow_action in actions:
        if not isinstance(flow_action, dict) or flow_action.get("type") != "conditional_branch":
            continue
        for condition in (flow_action.get("config") or {}).get("conditions") or []:
            filters = condition.get("filters") if isinstance(condition, dict) else None
            if isinstance(filters, dict) and (filter_cohort_ids(filters) or filter_action_ids(filters)):
                return True
    return False


def _reject_clock_based_wait(config: dict, team: Team) -> None:
    """
    Refuse a wait the subscription matcher could never wake.

    Two conditions qualify: one that depends on the clock rather than on something happening, and
    one that reads a group property, which arrives on no stream the matcher keys parked jobs by.
    Either can only be advanced by the periodic re-check. Rejecting them at save time is what
    allows that re-check to be removed.
    """
    filters = (config.get("condition") or {}).get("filters")
    if not filters:
        return

    try:
        expr = compile_filters_expr(filters, team)
    except Exception as e:
        # Fail closed. Nothing else inspects a wait's condition at save time, so swallowing this would
        # let an unwakeable wait through whenever compilation trips on something the shape serializer
        # doesn't check - a condition referencing a deleted action raises Action.DoesNotExist here, for
        # instance. If we can't read the condition we can't claim a stream will wake it.
        logger.warning("workflows.wait_condition_uncompilable", error=str(e))
        raise serializers.ValidationError(
            {
                "config": (
                    "This wait's condition could not be read, so we can't tell how it would be woken. "
                    "Check the events, actions and properties it refers to still exist."
                )
            }
        )

    group_field = find_group_field(expr)
    if group_field:
        raise serializers.ValidationError(
            {
                "config": (
                    "This wait's condition uses a group property. A group change does not identify the "
                    "people waiting on it, so nothing can advance this wait and it would run to its "
                    "maximum wait time. Use a person property, or wait for an event instead."
                )
            }
        )

    clock_function = find_clock_function(expr)
    if not clock_function:
        return

    raise serializers.ValidationError(
        {
            "config": (
                f"This wait uses {clock_function}(), so it depends on the current time rather than on "
                "something happening, and it can only advance once the workflow checks it again. "
                "To wait for a point in time, use a delay step, then add this condition to the step "
                "after it."
            )
        }
    )


def live_secret_map(instance: WorkflowEditState, template_cache: Optional[TemplateCache] = None) -> dict[str, dict]:
    return merge_secret_maps(plaintext_secret_map(instance.actions, template_cache), instance.encrypted_inputs)


def existing_secret_map(instance: WorkflowEditState, template_cache: Optional[TemplateCache] = None) -> dict[str, dict]:
    # Every stored secret a masked re-save may need to recover, later sources winning: legacy
    # plaintext (live, then draft), then the encrypted live map, then the encrypted draft map.
    result = plaintext_secret_map(instance.actions, template_cache)
    result = merge_secret_maps(result, plaintext_secret_map((instance.draft or {}).get("actions"), template_cache))
    result = merge_secret_maps(result, instance.encrypted_inputs)
    return merge_secret_maps(result, instance.draft_encrypted_inputs)


def snapshot_flow_content(flow: WorkflowEditState) -> dict:
    return snapshot_content({field: getattr(flow, field) for field in DRAFT_CONTENT_FIELDS})


def item_id(item: Any) -> Any:
    return item.get("id") if isinstance(item, dict) else None


def strip_proposal_secrets(content: dict, live_content: dict, template_cache: Optional[TemplateCache] = None) -> dict:
    """Strip secret inputs from a proposal's content, classifying each step against the live step it
    patches. A patch carries only the fields it changes, so it can set a secret input without the
    `type` or `template_id` that says the input is secret, and `strip_content_secrets` alone would
    store that value in plaintext."""
    stripped = strip_content_secrets(content, template_cache)
    actions = stripped.get("actions")
    if not isinstance(actions, list):
        return stripped
    live_by_id = {item_id(item): item for item in live_content.get("actions") or []}
    for item in actions:
        live_step = live_by_id.get(item_id(item))
        inputs = (item.get("config") or {}).get("inputs") if isinstance(item, dict) else None
        if live_step is None or not isinstance(inputs, dict):
            continue
        for key in secret_keys_for_action(deep_merge(deepcopy(live_step), item), template_cache):
            inputs.pop(key, None)
    return stripped


def _validation_error_message(error: exceptions.ValidationError) -> str:
    detail = error.detail
    if isinstance(detail, list) and detail:
        return str(detail[0])
    return str(detail)


def _first_error_string(detail: Any) -> Optional[str]:
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        for item in detail:
            if message := _first_error_string(item):
                return message
    if isinstance(detail, dict):
        for value in detail.values():
            if message := _first_error_string(value):
                return message
    return None


# A trigger config's `type` doubles as its filter source, so the two vocabularies are the same set.
DATA_WAREHOUSE_TRIGGER_TYPES = DATA_WAREHOUSE_SOURCES


# The "Create AI task" step. Its inputs name things (connectors, a model, a repository) that
# only make sense checked against live state, so it gets extra save-time checks beyond the
# generic input-shape validation every function step goes through.
_CREATE_TASK_TEMPLATE_ID = "template-posthog-create-task"

# The "Run scout" step. Scouts belong to the project's main environment, and the runtime dispatch
# in start_workflow_scout_run refuses a child environment's workflow with no human credential to
# re-authorize against it. That refusal is otherwise invisible until the step first runs: the
# build panel only hides the node, and the catalog still advertises it to a child-environment
# workflow built through the API or MCP.
_RUN_SCOUT_TEMPLATE_ID = "template-posthog-run-scout"

# The "Classify with AI" step. The classification endpoint refuses categories outside its limits with a
# 400, which fails the step on every run, so a strict save applies the same limits.
_CLASSIFY_TEMPLATE_ID = "template-posthog-classify"

# The scan runs as the workflow's owner, but whoever saves the step chooses which sessions it reads and
# where the answers go, so the editor needs recording access too.
_REPLAY_VISION_TEMPLATE_ID = "template-posthog-replay-vision"
# Each group lists the scopes that grant one thing the step needs: reading recordings, and starting scans,
# which the scan APIs gate on scanner write.
_REPLAY_VISION_STEP_SCOPES = (
    ("session_recording:read", "session_recording:write"),
    ("replay_scanner:write",),
)


def _fill_default_push_title(inputs: Any, input_schema: list[dict[str, Any]] | None) -> None:
    # The title stopped being required so silent pushes can omit it, and the inputs serializer only fills defaults
    # for required inputs. API callers that leave it out of a visible push still get the template's default title.
    if not isinstance(inputs, dict) or "title" in inputs:
        return
    delivery = inputs.get("delivery")
    if isinstance(delivery, dict) and delivery.get("value") == "silent":
        return
    default = next((schema.get("default") for schema in input_schema or [] if schema.get("key") == "title"), None)
    if default is not None:
        inputs["title"] = {"value": default}


def _validate_push_action(inputs: Any) -> None:
    if not isinstance(inputs, dict):
        return

    def value(key: str) -> Any:
        entry = inputs.get(key)
        return entry.get("value") if isinstance(entry, dict) else None

    delivery = value("delivery") or "notification"
    title = value("title")
    if delivery != "silent" and not (isinstance(title, str) and title.strip()):
        raise serializers.ValidationError({"inputs": {"title": "Add a notification title."}})


def _strip_client_compiled_filter_keys(filters: Any) -> None:
    # A lenient draft keeps its raw filters when they fail validation, and a test invocation forwards them to the
    # CDP worker, which runs any bytecode it finds. Only server compilation may write these keys, so a filter
    # without them fails closed in the worker.
    if isinstance(filters, dict):
        for key in ("bytecode", "bytecode_error", "bytecode_contract", "transpiled"):
            filters.pop(key, None)


def _strip_replay_vision_code(inputs: Any) -> None:
    # A draft keeps its raw inputs when they fail validation, so client-compiled code or a Liquid template can still
    # be there. The engine would render those instead of the literal value the access checks read.
    analysis = inputs.get("analysis") if isinstance(inputs, dict) else None
    if isinstance(analysis, dict):
        for key in ("bytecode", "transpiled", "templating"):
            analysis.pop(key, None)


def _replay_vision_missing_scopes(request: Request | None) -> list[str]:
    """The scopes a token must add to save or run a Replay Vision step."""
    scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    if scopes is None or "*" in scopes:
        return []
    return [accepted[0] for accepted in _REPLAY_VISION_STEP_SCOPES if not any(s in scopes for s in accepted)]


def _replay_vision_scope_message(scope: str) -> str:
    return f"The Replay Vision step needs a key with the {scope} scope."


def _replay_vision_step_error(request: Request | None, team: Team, inputs: Any) -> str | None:
    """Why the caller may not save or live-test a Replay Vision step with these inputs, or None."""
    _strip_replay_vision_code(inputs)
    if missing_scopes := _replay_vision_missing_scopes(request):
        return _replay_vision_scope_message(missing_scopes[0])
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or isinstance(user, SyntheticUser):
        return None
    analysis = inputs.get("analysis") if isinstance(inputs, dict) else None
    setup = analysis.get("value") if isinstance(analysis, dict) else None
    scanner_id: uuid_mod.UUID | None = None
    if isinstance(setup, dict) and setup.get("type") == "scanner":
        try:
            scanner_id = uuid_mod.UUID(str(setup.get("scanner_id")))
        except ValueError:
            # A strict save refuses the incomplete setup; a draft may keep it.
            return None
    # One save or run can hold several Replay Vision steps; each distinct scanner is checked once per request.
    cache: dict[uuid_mod.UUID | None, str | None] = request.__dict__.setdefault("_replay_vision_editor_errors", {})
    if scanner_id not in cache:
        cache[scanner_id] = workflow_scan_editor_error(user=user, team=team, scanner_id=scanner_id)
    return cache[scanner_id]


def _require_replay_vision_editor_access(request: Request | None, context: dict[str, Any], actions: Any) -> None:
    get_team = context.get("get_team")
    if get_team is None:
        return
    for step in actions if isinstance(actions, list) else []:
        config = (step.get("config") or {}) if isinstance(step, dict) else {}
        if config.get("template_id") != _REPLAY_VISION_TEMPLATE_ID:
            continue
        error = _replay_vision_step_error(request, get_team(), config.get("inputs"))
        if error is not None:
            raise serializers.ValidationError({"variables": error})


REPOSITORY_SHAPE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

MIN_WORKFLOW_TASK_MAX_PARALLEL_TASKS = 1
MAX_WORKFLOW_TASK_MAX_PARALLEL_TASKS = 100


class _TriggerSourceTemplate(NamedTuple):
    template_id: str
    event: str
    distinct_id: str


# Non-event trigger types are each backed by one fixed built-in "source" template. These live outside
# the destination template catalog (cdp-function-templates-list is type=destination), so callers told to
# "discover the template like a function node" never find them and loop on a bare "Template not found".
# Name the exact literal instead, along with the event/distinct_id inputs that template needs: the
# request reaching it differs per trigger type, and a webhook-shaped mapping on the other two saves
# fine and only fails once triggered (manual 400s every run; a pixel silently drops the hit and still
# returns its 200 GIF), which just moves the authoring loop one step later.
_FIXED_TRIGGER_TEMPLATES = {
    "webhook": _TriggerSourceTemplate("template-source-webhook", "{request.body.event}", "{request.body.distinct_id}"),
    "manual": _TriggerSourceTemplate("template-source-webhook", "$workflow_triggered", "{request.body.user_id}"),
    "tracking_pixel": _TriggerSourceTemplate(
        "template-source-webhook-pixel", "{request.query.ph_event}", "{request.query.ph_distinct_id}"
    ),
}


def _looks_like_uuid(value: str) -> bool:
    try:
        uuid_mod.UUID(value)
        return True
    except (ValueError, AttributeError, TypeError):
        return False


CLASSIFIED_WORKFLOW_EVENTS: Final = frozenset({"hog_flow_created", "hog_flow_activated", "hog_flow_draft_published"})
# Published workflows split by the A/B test flag are the baseline for how many workflows run a test.
PUBLISHED_WORKFLOW_EVENTS: Final = frozenset({"hog_flow_activated", "hog_flow_draft_published"})


def _classification_properties(
    event: str, instance: "Workflow | WorkflowRef | WorkflowEditState | _DeletedWorkflow"
) -> Mapping[str, object]:
    if event not in CLASSIFIED_WORKFLOW_EVENTS or not isinstance(instance, Workflow):
        return {}
    return lifecycle_event_properties(instance.origin_product, instance.actions, instance.trigger)


def _entry_attempt_id(result: WorkflowWriteResult) -> Optional[str]:
    entry_attempt_id = result.current.get("entry_attempt_id")
    return str(entry_attempt_id) if entry_attempt_id else None


def _parse_uuid_or_none(value: Any) -> Optional[uuid_mod.UUID]:
    try:
        return uuid_mod.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _apply_fixed_template_id(config: dict, template_id: str, fixed_template_id: str, *, strict: bool) -> str:
    """template_id on fixed-template steps is fully determined by the step type, so infer it when
    omitted instead of rejecting for leaving out a constant, and move a UUID-shaped value (a saved
    library template reference, the dominant authoring mistake) into config.template_uuid where it
    belongs. Returns the template_id the step should resolve."""
    if not template_id:
        config["template_id"] = fixed_template_id
        return fixed_template_id
    if template_id == fixed_template_id:
        return template_id
    library_uuid = _parse_uuid_or_none(template_id)
    if library_uuid is None:
        if strict:
            # A different literal template on a fixed-template step is never legitimate: the worker
            # executes by template, so a mislabeled step (an sms step carrying template-email) would
            # run the other channel's send and dodge that channel's checks, like the email tier cap.
            # Non-strict (internal re-save) passes through so a legacy stored mismatch cannot brick
            # unrelated edits; it is rejected the next time a person saves the step.
            raise serializers.ValidationError(
                {
                    "template_id": (
                        f"template_id must be the literal '{fixed_template_id}' for this step type, "
                        f"not '{template_id}'."
                    )
                }
            )
        return template_id
    if config.get("template_uuid") and _parse_uuid_or_none(config["template_uuid"]) != library_uuid:
        raise serializers.ValidationError(
            {
                "template_id": (
                    f"Ambiguous template reference: template_id holds UUID '{template_id}' but "
                    f"config.template_uuid is already '{config['template_uuid']}'. Set template_id "
                    f"to the literal '{fixed_template_id}' and keep the saved template's UUID in "
                    "config.template_uuid."
                )
            }
        )
    # Persist the canonical hyphenated form: uuid.UUID also accepts 32-hex, braced, and URN
    # forms, but the CDP worker validates function_push's template_uuid with a strict UUID
    # schema, so a non-canonical form would save fine and then fail the worker's parse.
    config["template_uuid"] = str(library_uuid)
    config["template_id"] = fixed_template_id
    return fixed_template_id


# Email-body keys a saved library template can supply. `from`/`to` are deliberately absent:
# sender identity and the recipient expression are step-level decisions, so they always come
# from the caller.
_TEMPLATE_EMAIL_BODY_KEYS = ("subject", "text", "html", "design")

# Materialization must not persist more content than the request-body ceiling lets a caller
# send inline: many tiny steps referencing one large template would otherwise amplify a small
# request into an oversized write. Cumulative across all steps in one save.
MATERIALIZED_TEMPLATE_CONTENT_MAX_BYTES = settings.DATA_UPLOAD_MAX_MEMORY_SIZE


def _apply_email_template_content(config: dict, team: Team, strict: bool, context: dict) -> None:
    """Materialize a referenced saved template's email body into the step's inputs at save,
    mirroring what the web editor does when a template is picked (snapshot semantics: later
    template edits don't propagate). Only fires when the caller supplied no body at all — a
    caller-authored body always wins, and then template_uuid is provenance only. Under strict
    (programmatic) validation an unresolvable reference is a 400; lenient web/internal saves
    skip it so re-saves of already-accepted drafts can't start failing."""
    template_uuid = config.get("template_uuid")
    if not template_uuid:
        return
    inputs = config.get("inputs")
    email_input = inputs.get("email") if isinstance(inputs, dict) else None
    value = email_input.get("value") if isinstance(email_input, dict) else None
    if isinstance(value, dict) and any(value.get(key) for key in _TEMPLATE_EMAIL_BODY_KEYS):
        return

    try:
        parsed_uuid = uuid_mod.UUID(str(template_uuid))
    except (ValueError, AttributeError, TypeError):
        parsed_uuid = None
    # Memoized per request: a drip sequence reuses one template across steps, and the actions
    # list validates one action at a time, so without this each step re-queries the same row.
    # The context dict is shared across the many=True action list, so the memo (and the
    # materialized-bytes counter below) span all steps in one request.
    template_cache: dict[str, Optional[dict]] = context.setdefault("_message_template_cache", {})
    cache_key = str(parsed_uuid)
    if parsed_uuid is None:
        email_content = None
    elif cache_key in template_cache:
        email_content = template_cache[cache_key]
    else:
        email_content = get_email_template_content(team.id, parsed_uuid)
        template_cache[cache_key] = email_content
    if not isinstance(email_content, dict) or not any(email_content.get(key) for key in _TEMPLATE_EMAIL_BODY_KEYS):
        if strict:
            raise serializers.ValidationError(
                {
                    "template_uuid": (
                        f"template_uuid '{str(template_uuid)[:100]}' doesn't match a saved email template in "
                        "this project. List templates with workflows-list-email-templates, or author the email "
                        "inline in config.inputs.email.value."
                    )
                }
            )
        return

    body = {key: email_content[key] for key in _TEMPLATE_EMAIL_BODY_KEYS if email_content.get(key)}
    # Applies on lenient saves too: the lenient path is caller-selectable (a request header),
    # so a strict-only cap would leave the amplification open.
    materialized_bytes = context.get("_materialized_template_bytes", 0) + len(json.dumps(body))
    if materialized_bytes > MATERIALIZED_TEMPLATE_CONTENT_MAX_BYTES:
        raise serializers.ValidationError(
            {
                "template_uuid": (
                    "Referenced templates expand into too much email content for one workflow save. "
                    "Use fewer or smaller templates, or author the email bodies inline."
                )
            }
        )
    context["_materialized_template_bytes"] = materialized_bytes
    # Body keys are template-sourced once materialization is decided: a falsy placeholder the
    # detection above just ignored (subject: null) must not clobber the template's content.
    carried_over = (
        {key: item for key, item in value.items() if key not in _TEMPLATE_EMAIL_BODY_KEYS}
        if isinstance(value, dict)
        else {}
    )
    merged_value = {**body, **carried_over}
    merged_input = dict(email_input) if isinstance(email_input, dict) else {}
    merged_input["value"] = merged_value
    # Library template content is always Liquid; only default it, never override the caller.
    merged_input.setdefault("templating", "liquid")
    if not isinstance(inputs, dict):
        inputs = {}
        config["inputs"] = inputs
    inputs["email"] = merged_input


def _describe_unknown_template(action: dict, template_id: str) -> str:
    if action.get("type") == "trigger":
        trigger_type = (action.get("config") or {}).get("type", "")
        source = _FIXED_TRIGGER_TEMPLATES.get(trigger_type)
        if source:
            return (
                f"Template not found. A '{trigger_type}' trigger uses the built-in source template "
                f"'{source.template_id}' - set config.template_id to that exact literal. It is NOT in the "
                "destination template catalog, so don't look it up there. This trigger type also needs "
                f"config.inputs.event = {{value: '{source.event}'}} and "
                f"config.inputs.distinct_id = {{value: '{source.distinct_id}'}} - these values are specific "
                f"to a '{trigger_type}' trigger, so don't copy another type's."
            )

    fixed_id = STEP_TYPE_TEMPLATE_IDS.get(action.get("type", ""))
    if fixed_id and _looks_like_uuid(template_id):
        return (
            f"Template not found. template_id must be the literal '{fixed_id}' for this step type. "
            "To use a saved template from the library, set config.template_uuid to its UUID instead."
        )
    if fixed_id:
        return f"Template not found. template_id must be the literal '{fixed_id}' for this step type."
    if _looks_like_uuid(template_id):
        return (
            "Template not found. Function steps reference a destination template id like "
            "'template-webhook' (discover them with the template catalog), not a UUID."
        )
    return "Template not found"


def _describe_action_errors(errors: list[Any], actions: list[dict], blocked: str = "enable this workflow") -> str:
    # The many=True error list mirrors the actions list, with {} entries for valid actions. Raising it
    # as-is gets flattened by the exception handler to that first empty dict, so the client sees "{}".
    # Name each offending step instead so the error points at what to fix.
    failures = []
    for action_data, error in zip(actions, errors):
        if not error:
            continue
        message = _first_error_string(error) or "Its configuration is invalid"
        name = action_data.get("name") if isinstance(action_data, dict) else None
        failures.append((name or "unnamed", message))
    if not failures:
        return f"Can't {blocked}. Fix the invalid steps and try again."
    steps = " ".join(f"Step '{name}': {message}{'' if message.endswith('.') else '.'}" for name, message in failures)
    if all(getattr(message, "code", None) == COHORT_NOT_READY_CODE for _, message in failures):
        # Nothing in the workflow needs a fix, so the message says to wait rather than to fix a step.
        return f"Can't {blocked} yet. {steps}"
    return f"Can't {blocked}. {steps}"


_EVENT_TRIGGER_NEEDS_A_TARGET = "Pick at least one event or property filter, or the trigger will never fire."


def _event_trigger_targets_something(filters: Any) -> bool:
    # Checked on the filters the serializer hands back, after it drops the keys a source does not
    # support, so a person-updates trigger that only named events counts as empty.
    if not isinstance(filters, dict):
        return False
    entries = [*(filters.get("events") or []), *(filters.get("actions") or [])]
    if any(isinstance(entry, dict) and entry.get("id") not in (None, "") for entry in entries):
        return True
    return any(isinstance(prop, dict) and prop.get("key") for prop in filters.get("properties") or [])


def _reject_empty_required_lists(input_schema: list[dict] | None, inputs: dict) -> None:
    # The shared input check skips every falsy value, so {}, 0 and false pass as well as []. A live push step with no
    # channel fails every send.
    for schema in input_schema or []:
        if not schema.get("required") or schema.get("type") != "integration_multi":
            continue
        item = inputs.get(schema["key"])
        value = item.get("value") if isinstance(item, dict) else None
        if not isinstance(value, list) or not value:
            raise serializers.ValidationError({"inputs": {schema["key"]: {"input": "This field is required."}}})


SANDBOX_SENDER_SET_UP_IN_WRITE = "sandbox_sender_set_up_in_write"
SANDBOX_SENDER_SETUP_FAILURES = Counter(
    "workflows_sandbox_sender_setup_failures_total",
    "Test sender setups that failed after a save or before a real test.",
    labelnames=["path"],
)
WORKFLOW_SAVE_ACTIONS = frozenset({"create", "update", "partial_update", "graph", "action_email", "publish"})


def _with_default_senders_on_new_email_steps(data: Any, instance: Any, context: dict) -> Any:
    actions = data.get("actions") if isinstance(data, dict) else None
    # The move to the test sender drops this field, so a bad value must be refused before it can be dropped.
    if isinstance(actions, list):
        _refuse_a_non_boolean_run_link_tag(actions)
    get_team = context.get("get_team")
    user = getattr(context.get("request"), "user", None)
    if (
        not isinstance(actions, list)
        or not context.get("default_new_email_steps_to_sandbox")
        or context.get("event_source") in (None, EventSource.WEB)
        or get_team is None
        or not isinstance(user, User)
        or (instance.origin_product if instance else data.get("origin_product"))
    ):
        return data
    stored_ids = (
        {
            action["id"]
            for action in [*(instance.actions or []), *((instance.draft or {}).get("actions") or [])]
            if isinstance(action, dict) and isinstance(action.get("id"), str)
        }
        if instance
        else set()
    )
    trimmed_stored_ids = {action_id.strip() for action_id in stored_ids}
    senderless_steps = [
        index
        for index, action in enumerate(actions)
        if isinstance(action, dict) and _has_no_sender(action) and action["id"].strip() not in trimmed_stored_ids
    ]
    new_steps = [
        index
        for index, action in enumerate(actions)
        if isinstance(action, dict) and can_default_to_sandbox(action) and action["id"] not in stored_ids
    ]
    if not senderless_steps and not new_steps:
        return data
    team = get_team()
    if not sandbox_adoption_enabled(team, user):
        return data
    deliverable = deliverable_own_sender_ids(team.id)
    if deliverable:
        sender_id = pick_default_email_sender(team.id, deliverable)
        if sender_id is None:
            return data
        without_address = [index for index in senderless_steps if not _has_custom_address(actions[index])]
        return _with_own_sender(data, actions, without_address, sender_id)
    if not new_steps or has_verified_own_sender(team.id) or not _can_set_up_sandbox_sender(team, user):
        return data
    try:
        check_sandbox_sender_available(team, user)
    except SandboxSenderUnavailable:
        return data
    converted = list(actions)
    moved = False
    for index in new_steps:
        step = _with_saved_template_content(actions[index], team, context)
        if step is not None:
            converted[index] = to_sandbox_action(step)
            moved = True
    if not moved:
        return data
    return {**data, "actions": converted}


def _refuse_a_non_boolean_run_link_tag(actions: list) -> None:
    for step_action in actions:
        if not isinstance(step_action, dict):
            continue
        config = step_action.get("config")
        if (
            isinstance(config, dict)
            and (step_action.get("type") == "function_email" or config.get("template_id") == "template-email")
            and not isinstance(config.get("run_link_tag_enabled", True), bool)
        ):
            raise serializers.ValidationError({"run_link_tag_enabled": "Must be true or false."})


def _has_no_sender(action: dict) -> bool:
    if (
        action.get("type") != "function_email"
        or not isinstance(action.get("id"), str)
        or not isinstance(action.get("config"), dict)
    ):
        return False
    sender = _email_value(action["config"]).get("from")
    if sender is None or sender == "":
        return True
    return (
        isinstance(sender, dict)
        and not sender.get("integrationId")
        and not sender.get("integrationIds")
        and (sender.get("email") is None or isinstance(sender.get("email"), str))
    )


def _email_value(config: dict) -> dict:
    inputs = config.get("inputs")
    email = inputs.get("email") if isinstance(inputs, dict) else None
    value = email.get("value") if isinstance(email, dict) else None
    return value if isinstance(value, dict) else {}


def _has_custom_address(action: dict) -> bool:
    sender = _email_value(action["config"]).get("from")
    return isinstance(sender, dict) and bool(sender.get("email"))


def _is_empty_sender_field(key: str, field: Any) -> bool:
    if field is None:
        return True
    if key in ("email", "name"):
        return isinstance(field, str) and field == ""
    return key == "integrationIds" and isinstance(field, list) and not field


def _with_own_sender(data: dict, actions: list, new_steps: list[int], sender_id: int) -> Any:
    if not new_steps:
        return data
    converted = list(actions)
    for index in new_steps:
        step = deepcopy(actions[index])
        config = step["config"]
        inputs: dict = config["inputs"] if isinstance(config.get("inputs"), dict) else {}
        email: dict = inputs["email"] if isinstance(inputs.get("email"), dict) else {}
        value = _email_value(config)
        sender: dict = value["from"] if isinstance(value.get("from"), dict) else {}
        kept = {key: field for key, field in sender.items() if not _is_empty_sender_field(key, field)}
        config["inputs"] = {
            **inputs,
            "email": {**email, "value": {**value, "from": {**kept, "integrationId": sender_id}}},
        }
        converted[index] = step
    return {**data, "actions": converted}


def _with_saved_template_content(action: dict, team: Team, context: dict) -> Optional[dict]:
    step = deepcopy(action)
    config = step["config"]
    try:
        _apply_fixed_template_id(
            config, config.get("template_id") or "", STEP_TYPE_TEMPLATE_IDS["function_email"], strict=False
        )
    except serializers.ValidationError:
        return None
    _apply_email_template_content(config, team, False, context)
    if config.get("template_uuid") and not _has_email_body(step):
        return None
    return step


def _test_sender_step_ids(actions: Any) -> list[str]:
    if not isinstance(actions, list):
        return []
    return [
        step["id"]
        for step in actions
        if isinstance(step, dict) and step.get("type") == SANDBOX_EMAIL_ACTION_TYPE and isinstance(step.get("id"), str)
    ]


def _saved_template_test_step(payload: dict[str, Any]) -> dict[str, Any]:
    actions = (payload.get("configuration") or {}).get("actions")
    step_id = payload.get("current_action_id")
    step = next((a for a in actions if isinstance(a, dict) and a.get("id") == step_id), {}) if actions else {}
    if step_id is None or step.get("type") != SANDBOX_EMAIL_ACTION_TYPE:
        raise exceptions.ValidationError(
            {
                "message_template_id": (
                    "A test of a saved template needs current_action_id to name a PostHog test sender step "
                    "in the configuration of the request."
                )
            }
        )
    return step


def _can_set_up_sandbox_sender(team: Team, user: User) -> bool:
    return authorization.check(
        resource=Resource(type=ResourceType.HOG_FLOW, project_id=team.id),
        action=Action.EDIT,
        subject=Subject(user_id=user.pk),
    )


def _has_email_body(action: dict) -> bool:
    inputs = action["config"].get("inputs")
    email = inputs.get("email") if isinstance(inputs, dict) else None
    value = email.get("value") if isinstance(email, dict) else None
    return isinstance(value, dict) and any(value.get(key) for key in _TEMPLATE_EMAIL_BODY_KEYS)


_WEEKDAYS = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}


def _reject_unmatchable_time_window_days(day: Any) -> None:
    if day in ("any", "weekday", "weekend"):
        return
    if isinstance(day, list) and day and all(isinstance(name, str) and name in _WEEKDAYS for name in day):
        return
    raise serializers.ValidationError(
        {"config": "day must be 'any', 'weekday', 'weekend', or a list of at least one weekday name."}
    )


def _should_validate_strictly(context: dict, is_draft: Optional[bool]) -> bool:
    # Non-draft saves always validate fully. Drafts stay lenient for the web UI builder (which saves
    # incomplete graphs mid-edit) and for internal re-saves (e.g. the refresh management command), which
    # only re-persist already-accepted data. Programmatic authoring clients (MCP, posthog-code, raw API)
    # validate drafts fully too, so an unsupported config is rejected at create rather than silently stored
    # and surfacing only at enable. The viewset sets event_source; absent it (internal/no request), drafts
    # stay lenient.
    if not is_draft:
        return True
    source = context.get("event_source")
    return source is not None and source != EventSource.WEB


def _normalize_slack_channel_filters(filters: dict) -> None:
    """Reduce a `channel` filter value to the bare Slack channel id, in place.

    The channel picker identifies a channel as ``C123|#name``, but the event carries ``C123``, so
    storing the picker's value verbatim compiles a filter that can never match. The frontend strips
    it too; this is here because the same dead filter is one API or MCP call away otherwise.
    """
    properties = filters.get("properties")
    if not isinstance(properties, list):
        return
    for prop in properties:
        if not isinstance(prop, dict) or prop.get("key") != "channel":
            continue
        value = prop.get("value")
        if isinstance(value, str):
            prop["value"] = value.split("|")[0]
        elif isinstance(value, list):
            prop["value"] = [item.split("|")[0] if isinstance(item, str) else item for item in value]


# Lowercasing only preserves meaning for an operator that compares the value as a literal
# string. `str.lower()` is not a case transform for a pattern - it turns "\D" into "\d", which
# inverts what the pattern matches, and "(?P<name>" into "(?p<name>", which RE2 refuses - and a
# presence operator carries the operator string rather than a repository name. The property
# compiler treats a missing operator as exact, as `_has_exact_string_filter` does below.
_LITERAL_REPOSITORY_OPERATORS = frozenset({"exact", "is_not"})


def _lowercase_repository_properties(properties: object) -> None:
    if not isinstance(properties, list):
        return
    for prop in properties:
        if not isinstance(prop, dict) or prop.get("key") != "repository":
            continue
        if (prop.get("operator") or "exact") not in _LITERAL_REPOSITORY_OPERATORS:
            continue
        value = prop.get("value")
        if isinstance(value, str):
            prop["value"] = value.lower()
        elif isinstance(value, list):
            prop["value"] = [item.lower() if isinstance(item, str) else item for item in value]


def _normalize_github_repository_filters(filters: dict) -> None:
    """Lowercase every `repository` filter value in place, to match the lowercased delivery property.

    GitHub treats "PostHog/posthog" and "posthog/posthog" as the same repository, but the exact
    filter does not, so a name typed in the wrong case compiles to a trigger that never fires.
    The compiler ANDs the conditions on an event entry with the global ones, so a repository
    filter written on the entry decides whether the trigger fires too.
    """
    _lowercase_repository_properties(filters.get("properties"))
    events = filters.get("events")
    for event in events if isinstance(events, list) else []:
        if isinstance(event, dict) and event.get("id") == "$github_event_received":
            _lowercase_repository_properties(event.get("properties"))


# Exact is the only operator that names channels. Channel ids are opaque (C0...), so
# substring and regex matching can't narrow meaningfully and patterns like ".*" or "C"
# match every channel; presence operators match every message and carry the operator
# string as their value, so a value check alone can't catch them; negations exclude
# channels rather than pick any. The property compiler treats a missing operator as exact.
_CHANNEL_RESTRICTING_OPERATORS = frozenset({"exact"})


def _has_slack_channel_filter(filters: dict) -> bool:
    """Whether the filters restrict the trigger to at least one Slack channel.

    The builder always writes this filter ("Please pick a Slack channel"), but the table's
    enable action, the raw API, and MCP authoring all reach activation without the builder,
    and a live slack-message trigger with no channel filter fires on every message in every
    channel the bot was ever invited to.
    """
    properties = filters.get("properties")
    if not isinstance(properties, list):
        return False
    for prop in properties:
        if not isinstance(prop, dict) or prop.get("key") != "channel":
            continue
        if (prop.get("operator") or "exact") not in _CHANNEL_RESTRICTING_OPERATORS:
            continue
        value = prop.get("value")
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, list) and any(isinstance(item, str) and item.strip() for item in value):
            return True
    return False


def _has_exact_string_filter(filters: dict, key: str) -> bool:
    """Whether the filters restrict the trigger by an exact, non-empty value for the given key.

    Shared by the GitHub trigger's repository and event-type requirements below - both need the
    same "is this key pinned to something" check that `_has_slack_channel_filter` does for
    Slack's channel.
    """
    properties = filters.get("properties")
    if not isinstance(properties, list):
        return False
    for prop in properties:
        if not isinstance(prop, dict) or prop.get("key") != key:
            continue
        if (prop.get("operator") or "exact") != "exact":
            continue
        value = prop.get("value")
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, list) and any(isinstance(item, str) and item.strip() for item in value):
            return True
    return False


def _existing_email_from_by_action(instance: WorkflowEditState, *, include_draft: bool = True) -> dict[str, list[dict]]:
    """Stored email sender overrides keyed by action id, live and draft variants both kept.

    Which variant a save should be compared against depends on how the request routes (a
    builder save targets the draft, a raw API write targets live), so validation grandfathers
    a value matching either - both are values already stored on the workflow.
    """
    result: dict[str, list[dict]] = {}
    draft = instance.draft if isinstance(instance.draft, dict) and include_draft else {}
    for actions in (instance.actions, draft.get("actions")):
        for stored_action in actions or []:
            if not isinstance(stored_action, dict) or not stored_action.get("id"):
                continue
            config = stored_action.get("config")
            inputs = config.get("inputs") if isinstance(config, dict) else None
            email_input = inputs.get("email") if isinstance(inputs, dict) else None
            value = email_input.get("value") if isinstance(email_input, dict) else None
            from_value = value.get("from") if isinstance(value, dict) else None
            if isinstance(from_value, dict):
                result.setdefault(stored_action["id"], []).append(from_value)
    return result


def _run_scout_note(inputs: object) -> str:
    """The "Run scout" step's note template, normalized to bare text. Blank is no note."""
    note_input = inputs.get("note") if isinstance(inputs, dict) else None
    value = note_input.get("value") if isinstance(note_input, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _live_run_scout_notes_by_action(instance: WorkflowEditState) -> dict[str, str]:
    """Live "Run scout" note templates keyed by action id. The draft is not read: restoring a
    revision and approving a suggestion write the draft without this check, so a note found only
    in the draft has no proof that someone with skill editor access wrote it."""
    result: dict[str, str] = {}
    for stored_action in instance.actions or []:
        if not isinstance(stored_action, dict) or not stored_action.get("id"):
            continue
        config = stored_action.get("config") or {}
        if config.get("template_id") != _RUN_SCOUT_TEMPLATE_ID:
            continue
        note = _run_scout_note(config.get("inputs"))
        if note:
            result[stored_action["id"]] = note
    return result


def _event_config_has_event_or_action(event_config: dict) -> bool:
    # An "events to wait for" / conversion entry that targets neither events nor actions compiles to
    # always-true bytecode and would fire on every incoming event. Action-based entries (events empty,
    # actions set) are real and kept. Shared by the wait_until_condition and conversion strips so the
    # rule lives in one place (mirrors hasEventOrActionTarget in the matcher consumer).
    filters = event_config.get("filters") or {}
    return bool(filters.get("events") or filters.get("actions"))


def _always_true(expr: ast.Expr) -> bool:
    if isinstance(expr, ast.Constant):
        # The property compiler writes a dropped filter as the constant 1.
        return isinstance(expr.value, (bool, int)) and bool(expr.value)
    if isinstance(expr, ast.Or):
        return any(_always_true(part) for part in expr.exprs)
    if isinstance(expr, ast.And):
        return all(_always_true(part) for part in expr.exprs)
    return False


def _refuse_vague_ab_test_goals(context: dict[str, Any], team: Team, actions: list[dict]) -> None:
    """Refuse to launch a conversion A/B test whose goal is malformed or counts every event as a conversion.

    A step that passes launches with the compiled goal, so the experiment measures what was checked."""
    for index, step_action in enumerate(actions):
        config = step_action.get("config") or {}
        if (
            step_action.get("type") != AB_TEST_ACTION_TYPE
            or "experiment_id" in config
            or config.get("metric") != HogFlowABTestMetric.CONVERSION
            or not config.get("goal")
        ):
            continue
        compiled = deepcopy(config["goal"])
        try:
            _compile_conversion(compiled, context, strict=True)
        except serializers.ValidationError as error:
            # Keyed by index, as the serializer keys step errors, so publish can name the step.
            raise serializers.ValidationError({"actions": cast(Any, {index: {"goal": error.detail}})})
        if not (compiled["events"] or compiled.get("filters")):
            raise serializers.ValidationError(
                {
                    "actions": cast(
                        Any, {index: {"goal": "A conversion metric needs a goal with an event or a property."}}
                    )
                }
            )
        # The goal converts when any of its parts matches, so one part that matches everything makes it match-all.
        parts = [entry["filters"] for entry in compiled["events"]]
        if compiled.get("filters"):
            parts.append({"properties": compiled["filters"]})
        # The experiment metric drops the test-account filter, so it can't make a match-all goal look specific.
        if any(_always_true(compile_filters_expr({**part, "filter_test_accounts": False}, team)) for part in parts):
            raise serializers.ValidationError(
                {
                    "actions": cast(
                        Any,
                        {
                            index: {
                                "goal": "This goal matches every event. Pick an event or action, or a property to match on."
                            }
                        },
                    )
                }
            )
        config["goal"] = compiled


def _compile_conversion(conversion: dict[str, Any], context: dict[str, Any], strict: bool) -> None:
    """Compile a conversion goal's filters in place, replacing any bytecode the client sent."""
    filters = conversion.get("filters")
    if filters:
        serializer = HogFunctionFiltersSerializer(data={"properties": filters}, context=context)
        if not strict:
            if serializer.is_valid():
                compiled_filters = serializer.validated_data
                conversion["filters"] = compiled_filters.get("properties", [])
                conversion["bytecode"] = compiled_filters.get("bytecode", [])
        else:
            serializer.is_valid(raise_exception=True)
            compiled_filters = serializer.validated_data
            conversion["filters"] = compiled_filters.get("properties", [])
            conversion["bytecode"] = compiled_filters.get("bytecode", [])
    if "bytecode" not in conversion:
        conversion["bytecode"] = []

    # Drop conversion "events" entries that target neither events nor actions, for the same
    # always-true reason as the wait_until_condition guard: an empty entry would mark
    # every incoming event as a conversion. Action-based entries (events empty, actions set)
    # are kept.
    conversion_events = [ec for ec in (conversion.get("events") or []) if _event_config_has_event_or_action(ec)]
    conversion["events"] = conversion_events
    for event_config in conversion_events:
        event_filters = event_config.get("filters")
        if event_filters is not None:
            event_serializer = HogFunctionFiltersSerializer(data=event_filters, context=context)
            if not strict:
                if event_serializer.is_valid():
                    event_config["filters"] = event_serializer.validated_data
                elif isinstance(event_filters, dict):
                    # Draft with invalid filters: never keep client-supplied bytecode.
                    # Conversion isn't revalidated on a status-only activation, so stored
                    # bytecode would activate unvalidated and the matcher would execute it.
                    # Strip it so the filter fails closed (no bytecode = never matches).
                    event_filters.pop("bytecode", None)
            else:
                event_serializer.is_valid(raise_exception=True)
                event_config["filters"] = event_serializer.validated_data


UTM_APPLY_BATCH_SIZE = 100
# (workflow id, edited at) pairs for the realtime "edited" signal. An alias, because `list` is a method on the viewset.
EditedWorkflows = list[tuple[str, str]]


def _edited_at(updated_at: datetime, draft_updated_at: Optional[datetime]) -> str:
    # Draft writes don't touch the live updated_at, so broadcast the newer of the two stamps;
    # otherwise an open builder never hears about content staged from another channel.
    if draft_updated_at and draft_updated_at > updated_at:
        return draft_updated_at.isoformat()
    return updated_at.isoformat()


class ApplyUtmDefaultsRequestSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(
        default=True, help_text="When true, only count the emails the change would update. Nothing is saved."
    )
    enable_where_off = serializers.BooleanField(
        default=False,
        help_text="Also turn UTM tags on in emails that have them off. Off by default, so those emails keep sending untagged links.",
    )


class ApplyUtmDefaultsResponseSerializer(serializers.Serializer):
    emails_updated = serializers.IntegerField(help_text="Email steps that get (or would get) the team defaults.")
    workflows_updated = serializers.IntegerField(help_text="Workflows and broadcasts that contain those email steps.")
    active_workflows_updated = serializers.IntegerField(
        help_text="Of those, the ones that are live, so their next send uses the new values."
    )
    emails_turned_on = serializers.IntegerField(help_text="Email steps where UTM tags get (or would get) turned on.")
    emails_off = serializers.IntegerField(
        help_text="Email steps in scope that have UTM tags off. enable_where_off turns them on."
    )
    workflows_without_access = serializers.IntegerField(
        help_text="Workflows with emails to update that you can't edit. They keep their old values."
    )
    workflows_failed = serializers.IntegerField(
        help_text="Workflows that could not be saved, for example because they fail validation. They keep their old values."
    )


class HogFlowEmailSendingRateLimitSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        min_value=1,
        max_value=1_000_000,
        help_text="Maximum number of emails this workflow sends per period.",
    )
    period = serializers.ChoiceField(
        choices=["minute", "hour"],
        help_text="Window the count applies to. Sends over the limit are delayed until capacity frees up, not dropped.",
    )

    def validate(self, data):
        # A PATCH propagates partial=True into nested serializers, which would let a lone
        # {"period": ...} skip the required count and store a shape the worker can't enforce.
        # The value is atomic: replace it whole or clear it with null.
        missing = [field for field in ("count", "period") if field not in data]
        if missing:
            raise serializers.ValidationError(f"Both count and period are required, missing: {', '.join(missing)}.")
        return data

    def to_representation(self, value):
        # Pass stored JSON through untouched so a legacy or hand-written row that doesn't match
        # the declared fields can still render (and be fixed) instead of crashing the read.
        return value


class BlastRadiusRequestSerializer(serializers.Serializer):
    filters = serializers.DictField(help_text="Property filters to apply")
    group_type_index = serializers.IntegerField(
        required=False, allow_null=True, help_text="Group type index for group-based targeting"
    )
    dedupe_key = serializers.ChoiceField(
        choices=list(SUPPORTED_DEDUPE_KEYS),
        required=False,
        allow_null=True,
        help_text="When 'email', count unique email addresses instead of persons, matching how batch email sends deduplicate recipients.",
    )
    sends_email = serializers.BooleanField(
        default=True,
        help_text="Whether the workflow contains an email step. The tiered audience limit only applies to "
        "email sends; SMS, push, and webhook batches keep the flat limit. Defaults to true.",
    )
    email_sending_rate_limit = HogFlowEmailSendingRateLimitSerializer(
        required=False,
        allow_null=True,
        help_text="The workflow's email sending rate limit. A slow enough rate raises the email audience limit. "
        "The response's rate_limited field says which rates qualify.",
    )
    refresh = serializers.BooleanField(
        default=False,
        help_text="Count the audience now instead of reusing a count from the last few minutes. "
        "Set it when the count decides whether a send may go ahead.",
    )


class RealtimeCohortStatusSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="The realtime cohort the audience sends to.")
    name = serializers.CharField(help_text="The cohort's name.")
    state = serializers.ChoiceField(
        choices=RealtimeAudienceCohortState.choices,
        help_text=(
            "'ready' when the cohort's membership is calculated. 'building' or 'rebuilding' while it is "
            "still calculating, when a send waits for it. 'needs_attention' when its calculation is stuck."
        ),
    )
    percent_complete = serializers.IntegerField(
        allow_null=True, help_text="How far the calculation has come, while the cohort is not ready."
    )


class RealtimeCohortRefSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID of the realtime cohort.")
    name = serializers.CharField(help_text="Name of the realtime cohort.")


class RateLimitedAudienceSerializer(serializers.Serializer):
    max_emails_per_hour = serializers.IntegerField(
        help_text="The fastest email sending rate limit that raises the audience limit. A faster rate keeps the normal limit."
    )
    max_days = serializers.IntegerField(help_text="The most days a rate-limited send may take to reach everyone.")
    limit = serializers.IntegerField(
        help_text="The audience limit with a rate limit of max_emails_per_hour. A slower rate allows fewer people."
    )


class BlastRadiusSerializer(serializers.Serializer):
    affected = serializers.IntegerField(help_text="Number of users matching the filters")
    total = serializers.IntegerField(help_text="Total number of users")
    limit = serializers.IntegerField(help_text="Maximum allowed audience size for batch triggers for this team.")
    dedupe_key = serializers.ChoiceField(
        choices=list(SUPPORTED_DEDUPE_KEYS),
        allow_null=True,
        help_text="The dedupe key that was actually applied to 'affected'. 'email' means it counts unique email addresses; null means it counts persons.",
    )
    confirm_token = serializers.CharField(
        help_text=(
            "Proof this audience was previewed: pass it to the batch dispatch (confirm_token) after "
            "echoing 'affected' to the user. Signs these exact filters; expires in 15 minutes."
        ),
    )
    realtime_cohort = RealtimeCohortStatusSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Set when the audience is one realtime cohort. 'affected' is then the cohort's last calculated "
            "size, and a batch run waits until the cohort is ready."
        ),
    )
    realtime_cohort_with_other_conditions = RealtimeCohortRefSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Set when a realtime cohort shares the audience with other conditions. Saving that audience fails: "
            "a realtime cohort has to be the only condition."
        ),
    )
    rate_limited = RateLimitedAudienceSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Set when an email sending rate limit can raise 'limit'. A send at a slow enough rate leaves part of the "
            "project's daily email allowance to its other workflows, so it may reach more people over several days."
        ),
    )
    skipped_test_account_filters = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Keys of the project's test account filters this audience leaves out because they only apply to events, "
            "such as event properties. Empty unless the audience filters out test accounts."
        ),
    )


class InternalBatchJobAudienceSnapshotSerializer(serializers.Serializer):
    """Response contract for the internal audience snapshot endpoint. Mirrors
    AudienceSnapshotResponse in nodejs hogflow-batch-person-query.service.ts."""

    status = serializers.ChoiceField(
        choices=HogFlowBatchJobAudienceStatus.choices,
        help_text="Where the audience resolution got to: resolving, ready, or failed.",
    )
    audience_size = serializers.IntegerField(
        allow_null=True, help_text="Number of persons in the stored audience once it is ready."
    )
    error = serializers.CharField(
        allow_null=True, help_text="Why the audience could not be resolved, in words meant for the customer."
    )
    skipped_test_account_filters = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Keys of the project's test account filters this run left out because they only apply to events. "
            "Empty until the audience is ready."
        ),
    )


class InternalBlastRadiusPersonsSerializer(serializers.Serializer):
    """Response contract for one page of a batch run's stored audience, read by the Node batch resolver."""

    users_affected = serializers.ListField(
        child=serializers.CharField(),
        help_text="Person identifiers in this page, in stable pagination order.",
    )
    cursor = serializers.CharField(
        allow_null=True,
        help_text="Cursor for the next call, or null when this page is the last.",
    )
    has_more = serializers.BooleanField(help_text="Whether another page may follow.")


class InternalProcessedSchedulesSerializer(serializers.Serializer):
    """Response contract for the internal due-schedules endpoint, read by the scheduler service."""

    processed = serializers.ListField(
        child=serializers.CharField(), help_text="Ids of due schedules that dispatched a run."
    )
    initialized = serializers.ListField(
        child=serializers.CharField(), help_text="Ids of new schedules that got their first run time."
    )
    failed = serializers.ListField(
        child=serializers.CharField(), help_text="Ids of due schedules that failed to dispatch."
    )


class InternalBatchJobStatusSerializer(serializers.Serializer):
    """Response contract for the internal batch job status write, read by the Node batch resolver."""

    id = serializers.CharField(help_text="Batch job id.")
    status = serializers.CharField(help_text="Status of the batch job after the call.")
    no_op = serializers.BooleanField(help_text="True when the job was already terminal and nothing changed.")


class InternalAccountAudienceSerializer(serializers.Serializer):
    """Response contract for the internal account audience endpoint, read by the Node batch resolver."""

    accounts = serializers.ListField(
        child=serializers.CharField(), help_text="Account group keys in this page, in stable pagination order."
    )
    cursor = serializers.CharField(
        allow_null=True, help_text="Cursor for the next call, or null when this page is the last."
    )
    has_more = serializers.BooleanField(help_text="Whether another page may follow.")
    group_type = serializers.CharField(allow_null=True, help_text="Group type the account keys belong to.")


class WorkflowGlobalStatsRequestSerializer(serializers.Serializer):
    after = serializers.CharField(
        required=False,
        default="-7d",
        help_text="Start of the window, matched on metric time. Relative ('-7d', '-24h') or ISO 8601. Defaults to -7d.",
    )
    before = serializers.CharField(
        required=False,
        help_text="End of the window. Same format as 'after'. Defaults to now.",
    )


class WorkflowStatsRowSerializer(serializers.Serializer):
    workflow_id = serializers.CharField(help_text="The workflow these counts are for.")
    succeeded = serializers.IntegerField(help_text="Successful invocations in the window.")
    failed = serializers.IntegerField(help_text="Failed invocations in the window.")


class HogFlowConfigFunctionInputsSerializer(serializers.Serializer):
    inputs_schema = InputsSchemaSerializer(required=False)
    inputs = InputsSerializer(required=False)

    def to_internal_value(self, data):
        # Weirdly nested serializers don't get this set...
        self.initial_data = data
        return super().to_internal_value(data)


class HogFlowEdgeType(models.TextChoices):
    CONTINUE = "continue", "continue"
    BRANCH = "branch", "branch"


class HogFlowEdgeSerializer(serializers.Serializer):
    to = serializers.CharField(help_text="Target action id.")
    type = serializers.ChoiceField(
        choices=HogFlowEdgeType.choices,
        help_text=(
            "continue: fall-through (sequential or the no-match path of conditional_branch). "
            "branch: requires 'index' matching config.conditions[index]."
        ),
    )
    index = serializers.IntegerField(
        required=False,
        help_text=(
            "Required for type='branch'. conditional_branch: index into config.conditions[index]. "
            "random_cohort_branch: index into config.cohorts[index]. "
            "ab_test: index into config.arms[index], so index 0 is control. "
            "wait_until_condition: use index:0 — it advances via the index:0 branch edge when it "
            "resolves (a condition match or an events entry firing)."
        ),
    )

    def get_fields(self):
        # 'from' is a Python keyword so it can't be a class attribute. Inject it here
        # so DRF / drf-spectacular still see a typed field on the wire.
        fields = super().get_fields()
        fields["from"] = serializers.CharField(help_text="Source action id.")
        return fields


# Schema-only typing for the polymorphic action config. The MCP tool schema is generated from this
# (via zod), the MCP server parses tool input with that zod schema, and handlers receive the PARSED
# result — a matched zod object branch strips keys it doesn't declare. The free-form branch is
# deliberately FIRST so it wins union parsing for every config shape: the typed
# wait_until_condition branch exists purely as shape guidance for agents and never strips or
# rejects anything.
_HOG_FLOW_WAIT_UNTIL_EVENT_SCHEMA = {
    "type": "object",
    "properties": {
        "filters": {
            "anyOf": [{"$ref": "#/components/schemas/HogFlowFilters"}, {"type": "null"}],
            "description": (
                "Event/action filters; the workflow wakes when a matching event fires. Must target "
                "at least one event or action (entries targeting neither are dropped)."
            ),
        },
        "name": {"type": "string", "description": "Optional display name."},
    },
}

HOG_FLOW_ACTION_CONFIG_SCHEMA = {
    "anyOf": [
        {
            "type": "object",
            "additionalProperties": True,
            "description": (
                "Config for every action type except wait_until_condition — see the field "
                "description for per-type shapes."
            ),
        },
        {
            "type": "object",
            "description": (
                "Config for type='wait_until_condition'. Provide 'condition' and/or 'events' — an "
                "events-only wait (no condition) is valid."
            ),
            "required": ["max_wait_duration"],
            "properties": {
                "condition": {
                    "type": "object",
                    "description": (
                        "Property-based wait condition; continues when the person matches. A condition "
                        "with no property filters is ignored — the wait then relies on 'events' and the "
                        "max_wait_duration timeout."
                    ),
                    "properties": {
                        "filters": {
                            "anyOf": [{"$ref": "#/components/schemas/HogFlowFilters"}, {"type": "null"}],
                            "description": "Property conditions, e.g. {properties: [{key, value, operator, type}]}.",
                        },
                        "name": {"type": "string", "description": "Optional display name."},
                    },
                },
                "events": {
                    "type": "array",
                    "items": _HOG_FLOW_WAIT_UNTIL_EVENT_SCHEMA,
                    "description": (
                        "Events to wait for: continues when ANY entry fires (OR'd with 'condition'). "
                        "Each entry: {filters: {events: [{id, name, type: 'events'}], actions?: [...]}, name?}."
                    ),
                },
                "max_wait_duration": {
                    "type": "string",
                    "description": "'<number><unit>' with unit s|m|h|d, e.g. '30m' (same rules as delay).",
                },
            },
        },
    ],
}


@extend_schema_field(HOG_FLOW_ACTION_CONFIG_SCHEMA)
class HogFlowActionConfigField(serializers.JSONField):
    # Runtime stays a lenient JSONField: per-type validation lives in HogFlowActionSerializer.validate.
    pass


MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE = 20
MAX_RENDERED_EMAIL_BYTES_PER_SAVE = 5_000_000
EMAIL_RENDER_SECONDS_PER_SAVE = 20
_DOCUMENT_EMAIL_ACTION_TYPES = ("function_email", SANDBOX_EMAIL_ACTION_TYPE)


def _document_email_value(action: dict) -> dict | None:
    config = action.get("config")
    config = config if isinstance(config, dict) else {}
    if action.get("type") not in _DOCUMENT_EMAIL_ACTION_TYPES and config.get("template_id") != "template-email":
        return None
    inputs = config.get("inputs")
    email = inputs.get("email") if isinstance(inputs, dict) else None
    value = email.get("value") if isinstance(email, dict) else None
    return value if isinstance(value, dict) else None


def _stored_action_emails(workflow: Any, *, from_draft: bool) -> dict[Any, dict | None]:
    """The stored email of each step, from the staged draft when the write lands there, else from the live workflow."""
    if workflow is None:
        return {}
    draft = getattr(workflow, "draft", None)
    actions = draft.get("actions") if from_draft and isinstance(draft, dict) else getattr(workflow, "actions", None)
    emails: dict[Any, dict | None] = {}
    for stored in actions if isinstance(actions, list) else []:
        if isinstance(stored, dict) and isinstance(stored.get("id"), str) and stored["id"] not in emails:
            emails[stored["id"]] = _document_email_value({**stored, "type": _DOCUMENT_EMAIL_ACTION_TYPES[0]})
    return emails


def _stored_action_email_value(workflow: Any, action_id: Any, *, from_draft: bool) -> dict | None:
    return _stored_action_emails(workflow, from_draft=from_draft).get(action_id) if isinstance(action_id, str) else None


def _needs_document_render(value: dict) -> bool:
    design = value.get("design")
    return "html" not in value and has_email_document(design if isinstance(design, dict) else None)


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _prerender_key(value: dict, previous: dict | None, fingerprints: dict[int, str]) -> str:
    """What a render is reused by. A stored email can be large and several steps can share one, so its fingerprint is
    taken once per save."""
    if id(previous) not in fingerprints:
        fingerprints[id(previous)] = _fingerprint(previous)
    return _fingerprint([value, fingerprints[id(previous)]])


def _check_render_deadline(context: dict) -> None:
    """One save's renders share a time budget, so a slow document can't hold a worker for every email in the save."""
    started = context.setdefault("_email_render_started", monotonic())
    if monotonic() - started > EMAIL_RENDER_SECONDS_PER_SAVE:
        raise serializers.ValidationError(
            {"actions": "Rendering the emails in this save took too long. Save fewer of them at a time."}
        )


def _refuse_too_many_document_renders(count: int) -> None:
    if count > MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE:
        raise serializers.ValidationError(
            {"actions": f"One save can render at most {MAX_EMAIL_DOCUMENT_RENDERS_PER_SAVE} email documents."}
        )


def _prerender_email_documents(workflow: Any, actions: list[dict], *, from_draft: bool, team_id: int) -> dict[str, Any]:
    """Each document-only email in `actions`, rendered against `workflow`, keyed by what it was rendered from. A
    locked write uses these instead of starting node processes while it holds the workflow's row."""
    pending: dict[str, tuple[dict, dict | None]] = {}
    fingerprints: dict[int, str] = {}
    stored_emails = _stored_action_emails(workflow, from_draft=from_draft)
    for step in actions:
        value = _document_email_value(step) if isinstance(step, dict) else None
        if value is None or not _needs_document_render(value):
            continue
        depth_problem = email_document_size_problem(value, check_size=False)
        if depth_problem:
            raise serializers.ValidationError({"actions": depth_problem})
        step_id = step.get("id")
        previous = stored_emails.get(step_id) if isinstance(step_id, str) else None
        pending.setdefault(_prerender_key(value, previous, fingerprints), (value, previous))
    _refuse_too_many_document_renders(len(pending))
    prerendered: dict[str, Any] = {}
    budget: dict = {}
    for key, (value, previous) in pending.items():
        _check_render_deadline(budget)
        rendered = deepcopy(value)
        try:
            render_document_email(rendered, previous, error_key="inputs", team_id=team_id)
        except serializers.ValidationError as error:
            prerendered[key] = error
            continue
        size = _rendered_size(rendered)
        _charge_rendered_email(budget, size)
        prerendered[key] = (rendered, size)
    return prerendered


def _rendered_size(email: dict) -> int:
    return sum(len(json.dumps(email.get(key), default=str)) for key in ("html", "text", "design"))


def _charge_rendered_email(context: dict, size: int) -> None:
    """Every step stores its own copy of a render, so a save's rendered emails share one size budget."""
    context["_rendered_email_bytes"] = context.get("_rendered_email_bytes", 0) + size
    if context["_rendered_email_bytes"] > MAX_RENDERED_EMAIL_BYTES_PER_SAVE:
        raise serializers.ValidationError(
            {
                "inputs": f"The emails one save renders can be at most {MAX_RENDERED_EMAIL_BYTES_PER_SAVE // 1_000_000} MB."
            }
        )


def _document_render_count(actions: Any) -> int:
    """How many distinct document-only emails a save's submitted steps would render."""
    documents = set()
    for step in actions if isinstance(actions, list) else []:
        value = _document_email_value(step) if isinstance(step, dict) else None
        if (
            value is not None
            and _needs_document_render(value)
            and not email_document_size_problem(value, check_size=False)
        ):
            documents.add(json.dumps(value, sort_keys=True, default=str))
    return len(documents)


class HogFlowActionSerializer(serializers.Serializer):
    # max_length bounds every downstream copy of the id (edges, action_redirects, worker cache);
    # real ids are short generated slugs, so 200 is generous.
    id = serializers.CharField(max_length=200, help_text="Unique node ID within the workflow.")
    name = serializers.CharField(max_length=400, help_text="Display name.")
    description = serializers.CharField(allow_blank=True, default="", help_text="Optional description.")
    on_error = serializers.ChoiceField(
        choices=["continue", "abort"],
        required=False,
        default=None,
        allow_null=True,
        help_text="On failure: continue (skip the action and proceed) or abort (stop the run).",
    )
    created_at = serializers.IntegerField(required=False, help_text="Created at (epoch ms). Frontend-managed.")
    updated_at = serializers.IntegerField(required=False, help_text="Updated at (epoch ms). Frontend-managed.")
    filters = HogFlowFiltersSerializer(
        required=False, default=None, allow_null=True, help_text="Property filters gating this action."
    )
    type = HogFlowActionTypeField(
        choices=SUPPORTED_ACTION_TYPES,
        help_text="One of: " + " | ".join(SUPPORTED_ACTION_TYPES) + ".",
    )
    config = HogFlowActionConfigField(
        help_text=(
            "Type-specific config keyed by action type. "
            "trigger: {type: event|webhook|manual|batch|schedule|tracking_pixel|internal-event, "
            "filters?}. "
            "An active event trigger must name at least one event, action or property filter; with "
            "filters.source 'person-updates' that means at least one property filter. "
            "internal-event requires filters.events naming one or more allowed event ids, and runs once "
            "for each matching event on the internal-events stream. Runs are person-less, so "
            "person-dependent steps are rejected. "
            "$slack_message_received takes filters: {properties: [<cond>]} over the message properties "
            "(channel, user, bot_id, text, subtype, is_thread_reply), and requires an exact-match channel "
            "filter; without one it runs on every message in every connected channel. "
            "$github_event_received takes filters: {properties: [<cond>]} over the delivery properties "
            "(repository, event_type, action, sender, bot_sender, own_app, author_association, actor_access, "
            "title, body, review_state, branch, repository_visibility), and requires exact-match repository "
            "and event_type filters; without them it runs on every delivery from every connected repository. "
            "webhook and "
            "manual triggers also require template_id: 'template-source-webhook', and tracking_pixel "
            "requires template_id: 'template-source-webhook-pixel'. "
            "filters shape: {events: [{id, name, type:'events', properties:[<cond>]}], properties:[<cond>], "
            "actions:[...], filter_test_accounts:<bool>}. <cond>: {key, value, operator, "
            "type: event|person|group}, or {key: 'id', type: 'cohort', value: <cohort_id>, operator: 'in'} "
            "to reference a cohort. "
            "batch triggers may set filters.audience_type: 'persons' (default) or 'accounts'. An accounts "
            "audience fans out one run per customer analytics account and takes account filters instead: "
            "properties entries of type 'account_custom_property' (key = definition id), plus "
            "tag_names: [<str>], assignment_status: 'all'|'assigned'|'unassigned', and "
            "assigned_to_user_ids: [<int>] when assignment_status is 'assigned'. "
            "all_roles_unassigned remains accepted for workflows saved before assignment_status was added. "
            "function*: {template_id, inputs: {<key>: {value: <str>}}}. Wrap values in {value:...} to enable "
            "hog templating ({person.x}, {event.x}); flat strings won't interpolate. "
            "function_email also accepts tracking_enabled?: <bool> (default true) - when false, no open "
            "pixel is injected, links are not rewritten, and the send skips ESP-level open/click tracking, "
            "so opens and clicks are not recorded for that step (delivery/bounce/unsubscribe still are). "
            "function_email also accepts run_link_tag_enabled?: <bool> (default true) - when false, tracked "
            "link clicks in that email are not connected to the sessions they start. The project setting "
            "workflows_config.email_workflow_run_link_tag_enabled turns it off for every email. "
            "function_email also accepts click_tracking_enabled?: <bool> (defaults to false when sensitive is true, "
            "true otherwise) to override link click tracking without turning off opens. "
            "function_push also accepts sensitive?: <bool> (default false) - when true, the notification is "
            "still sent but PostHog keeps no copy of its title, subtitle, body or image, and the run keeps "
            "no variables, so it can't be rerun. "
            "email_sandbox: {message_category_id?, message_category_type?: marketing|transactional, "
            "inputs: {email: {templating: hog|liquid, value: {to: {email, name?}, subject, preheader?, text?, "
            "html?, design?}}}}. Sends from the PostHog test sender to members of the organization only, "
            "so it takes no sender, reply-to, template, headers or attachments. Needs text or html. "
            "Only workflows, not broadcasts or templates, can hold it. "
            "Dictionary input values are template strings too — write booleans/numbers as single-expression "
            "templates ('{true}', '{42}'), which evaluate to the typed value. "
            "delay: waits a fixed span or until a per-person/-event date — set EXACTLY ONE of "
            "delay_duration or delay_until. {delay_duration: '<number><unit>'} where unit is s|m|h|d, "
            "at most 365d, 24h, 60m or 60s. "
            "Fractions OK ('1.5d'=36h). A larger value is rejected. "
            "delay_until: {expression: '<SQL>', offset?: '<±number><unit>'} waits until the date "
            "expression evaluates to (an ISO string, unix seconds, or a date value all resolve to the "
            "same instant); offset is a signed duration shifting it ('-1d' a day before, '2h' two hours "
            "after). expression is compiled server-side, so any bytecode sent with it is discarded. "
            "A person property is person.properties.<key>; an event property is properties.<key>, as the "
            "'event.' prefix resolves to nothing and aborts the run. "
            "Optional timezone (IANA name), use_person_timezone (read $geoip_time_zone) and "
            "fallback_timezone decide which zone a date with no offset of its own is read in; a date that "
            "states an offset, and unix seconds, ignore them. Default UTC. "
            "Optional sibling max_delay_duration (default 30d, at most 365d, same '<number><unit>' format) caps how "
            "far past the step's start the wait may run. "
            "conditional_branch: {conditions: [{filters}, ...]}. Index N matches the 'branch' edge with index:N. "
            "random_cohort_branch: {cohorts: [{percentage: <number>, name?}, ...]}. Index N matches the 'branch' "
            "edge with index:N; percentages are relative weights, so they should sum to 100 but a total above "
            "or below that still splits traffic in the given proportions. "
            "wait_until_condition: {condition: {filters}, events?: [{filters: {events: [{id, name, "
            "type: 'events'}], actions?: [...]}, name?}], max_wait_duration: <duration>} (same format as "
            "delay, at most 30d). Continues when condition.filters match OR any events entry fires; each events entry "
            "must target at least one event or action. On resolution (a condition match or any events "
            "entry firing) it advances via the 'branch' edge with index:0; the max_wait_duration timeout "
            "falls through the 'continue' edge. "
            "ab_test: {arms: [{key: 'control', weight}, {key, weight, holdout?}], metric: 'conversion' | "
            "'clicks', goal?}. Splits people between control and one challenger, and each person keeps their arm. "
            "goal: the test's own conversion goal, same shape as the workflow's conversion (events, filters, "
            "window); required when metric is 'conversion'. Its window defaults to '7d'. Once the workflow is "
            "published, config is {experiment_id} and that experiment holds the split, metric and goal. "
            "Weights are whole percents that add up to 100. holdout: true makes the challenger an empty arm "
            "that sends nothing. Wire one 'branch' edge per arm: index 0 is control, index 1 the challenger. "
            "Needs an event, cohort or persons batch trigger. Saving doesn't check the arm wiring, the trigger or "
            "what the goal matches; publishing does. "
            "exit: {reason}."
        ),
    )
    output_variable = serializers.JSONField(
        required=False,
        default=None,
        allow_null=True,
        help_text="Output variable for downstream actions: {key, result_path?, spread?, label?} or a list of those.",
    )

    def validate_output_variable(self, value):
        # The worker only parses {key, ...} objects; anything else stored here makes the whole flow
        # row unparseable for the worker. Coerce a bare key string to the canonical shape and reject
        # the rest at write time.
        if value is None:
            return value

        def coerce(entry: Any) -> dict:
            if isinstance(entry, str) and entry:
                return {"key": entry}
            if isinstance(entry, dict) and isinstance(entry.get("key"), str) and entry["key"]:
                return entry
            raise serializers.ValidationError(
                "output_variable must be an object with a non-empty string 'key' (or a list of those); "
                "a bare string is accepted as the key."
            )

        if isinstance(value, list):
            return [coerce(entry) for entry in value]
        return coerce(value)

    def to_internal_value(self, data):
        # Weirdly nested serializers don't get this set...
        self.initial_data = data
        return super().to_internal_value(data)

    _cohort_conditions_flag: Optional[bool] = None
    _condition_filter_groups_flag: Optional[bool] = None

    def _cohort_conditions_enabled(self) -> bool:
        if self._cohort_conditions_flag is None:
            self._cohort_conditions_flag = self._check_flag(WORKFLOWS_COHORT_CONDITIONS_FLAG)
        return self._cohort_conditions_flag

    def _condition_filter_groups_enabled(self) -> bool:
        if self._condition_filter_groups_flag is None:
            self._condition_filter_groups_flag = self._check_flag(WORKFLOWS_CONDITION_FILTER_GROUPS_FLAG)
        return self._condition_filter_groups_flag

    def _check_flag(self, flag: str) -> bool:
        try:
            request = self.context.get("request")
            user = getattr(request, "user", None)
            if user is None or user.is_anonymous or isinstance(user, SyntheticUser):
                return False
            get_team = self.context.get("get_team")
            if get_team is None:
                return False
            return _workflows_flag_rolled_out(flag, user, str(get_team().organization_id))
        except Exception:
            return False

    def _validate_cohort_trigger(self, action: dict) -> None:
        config = action.get("config") or {}
        cohort_id = config.get("cohort_id")
        if isinstance(cohort_id, bool) or not isinstance(cohort_id, int):
            raise serializers.ValidationError({"cohort_id": "Choose a cohort for this trigger."})
        if config.get("transition") not in COHORT_TRIGGER_TRANSITIONS:
            raise serializers.ValidationError({"transition": "Must be 'entered' or 'left'."})
        # The flag polices new adoption only, so an active flow keeps saving after a dial-down.
        stored = (self.context.get("stored_cohort_triggers") or {}).get(action.get("id"))
        unchanged = stored == {"cohort_id": cohort_id, "transition": config.get("transition")}
        if not unchanged and not self._cohort_conditions_enabled():
            raise serializers.ValidationError({"type": "Cohort triggers aren't available for this organization."})
        try:
            validate_realtime_cohorts(
                [cohort_id], self.context["get_team"](), require_ready=not self.context.get("is_draft")
            )
        except serializers.ValidationError as error:
            raise serializers.ValidationError({"cohort_id": error.detail})

    def _reject_behavioral_cohorts_in_audience(self, filters: dict, *, allow_realtime: bool) -> None:
        # Batch/schedule audiences resolve offline by precalculated membership and can't evaluate event
        # behavior the way it's intended; the UI hides behavioral cohorts from the audience picker. Mirror
        # that for API/MCP callers. Static cohorts are exempt regardless of how they were built — their
        # membership is frozen and precalculated — matching the audience-picker exemption in
        # _build_cohort_dependency_graph in products/cohorts/backend/models/dependencies.py.
        properties = filters.get("properties")
        if not isinstance(properties, list):
            return
        cohort_ids = [
            p["value"]
            for p in properties
            if isinstance(p, dict) and p.get("type") == "cohort" and p.get("value") is not None
        ]
        if not cohort_ids:
            return
        project_id = self.context["get_team"]().project_id

        # Behind the cohort-conditions flag, a realtime cohort can be a batch trigger's whole audience:
        # the batch resolver then pages its members from the realtime pipeline's Postgres table, which
        # holds no person properties. A schedule trigger starts one run with no person, so it never
        # reads the audience this way. An active flow keeps an audience it saved under the flag.
        realtime_cohort = find_realtime_behavioral_cohort(project_id, cohort_ids) if allow_realtime else None
        if realtime_cohort is not None and (
            realtime_cohort.id in (self.context.get("stored_realtime_audience_cohort_ids") or set())
            or self._cohort_conditions_enabled()
        ):
            if realtime_audience_cohort(project_id, filters) is None:
                raise serializers.ValidationError(
                    {
                        "filters": (
                            f"Cohort '{realtime_cohort.name}' is a real-time cohort, so the audience can only be "
                            "the people in it, with no other conditions and no test account filter. Add any "
                            "other conditions to the cohort itself."
                        )
                    }
                )
            # A stored audience stays editable after its team leaves the realtime pipeline; its runs are refused.
            if not realtime_cohort.can_finish and realtime_cohort.id not in (
                self.context.get("stored_realtime_audience_cohort_ids") or set()
            ):
                raise serializers.ValidationError({"filters": realtime_cohort_cant_finish_error(realtime_cohort)})
            # A cohort that is still calculating is accepted: a batch run waits until it is ready.
            return

        cohort_name = find_behavioral_cohort_name(project_id, cohort_ids)
        if cohort_name is not None:
            raise serializers.ValidationError(
                {
                    "filters": (
                        f"Cohort '{cohort_name}' targets event behavior, which batch/schedule audiences "
                        "can't evaluate. Use a static or property-based cohort, or an event trigger "
                        "for behavioral targeting."
                    )
                }
            )

    def _validate_create_task_action(self, inputs: dict) -> None:
        """Save-time checks for the "Create AI task" step beyond input shape: whether the
        chosen connectors, model and repository are actually usable, and the parallel-run
        limit is sane - so a misconfigured step fails here instead of only when it fires."""
        connectors = (inputs.get("connectors") or {}).get("value")
        if connectors:
            get_team = self.context.get("get_team")
            # No team to check against outside a request (internal re-saves) - nothing new is
            # being authored there, so there is nothing to validate.
            if get_team is not None:
                try:
                    resolve_connectors(get_team().id, connectors)
                except WorkflowTaskConnectorsInvalid as e:
                    raise serializers.ValidationError(
                        {
                            "inputs": {
                                "connectors": (
                                    f"MCP server(s) not shared with the project or disabled: {e.invalid_ids}"
                                )
                            }
                        }
                    )

        sandbox_environment = (inputs.get("sandbox_environment") or {}).get("value")
        get_team = self.context.get("get_team")
        if sandbox_environment and get_team is not None:
            try:
                validate_sandbox_environment(get_team().id, str(sandbox_environment))
            except WorkflowTaskSandboxEnvironmentInvalid as e:
                raise serializers.ValidationError({"inputs": {"sandbox_environment": str(e)}})

        skills = (inputs.get("skills") or {}).get("value")
        if skills:
            owner_id = self.context.get("workflow_owner_id")
            if get_team is not None and owner_id is not None:
                try:
                    validate_skill_names(get_team(), owner_id, skills)
                except WorkflowTaskSkillsInvalid as e:
                    raise serializers.ValidationError({"inputs": {"skills": str(e)}})

        repository_value = (inputs.get("repository") or {}).get("value") or []
        repositories = [repository_value] if isinstance(repository_value, str) else repository_value
        if not all(REPOSITORY_SHAPE.fullmatch(repository) for repository in repositories):
            raise serializers.ValidationError(
                {"inputs": {"repository": "Each repository must be an organization/repo name like your-org/your-repo."}}
            )
        if len({repository.lower() for repository in repositories}) != len(repositories):
            raise serializers.ValidationError({"inputs": {"repository": "Each repository can only be added once."}})

        model_value = (inputs.get("model") or {}).get("value") or {}
        model = model_value.get("model")
        reasoning_effort = model_value.get("reasoning_effort")
        if model:
            # An empty catalogue means the gateway is unreachable, not that no model is valid -
            # skip rather than block every save during an outage.
            admitted = product_model_choices("workflows", offered_only=False)
            if admitted:
                choice = next((c for c in admitted if c.model == model), None)
                if choice is None:
                    raise serializers.ValidationError({"inputs": {"model": f"'{model}' is not an available model."}})
                if reasoning_effort and (
                    error := get_reasoning_effort_error(choice.runtime_adapter, model, reasoning_effort)
                ):
                    raise serializers.ValidationError({"inputs": {"model": error}})

        max_parallel_tasks = (inputs.get("max_parallel_tasks") or {}).get("value")
        if max_parallel_tasks is not None:
            # Matches the runtime IntegerField's own leniency (a "5.0" from an API client
            # coerces to 5 there) while still catching a fractional value or a bool, neither
            # of which the runtime field accepts.
            is_whole_number = (isinstance(max_parallel_tasks, int) and not isinstance(max_parallel_tasks, bool)) or (
                isinstance(max_parallel_tasks, float) and max_parallel_tasks.is_integer()
            )
            if not is_whole_number or not (
                MIN_WORKFLOW_TASK_MAX_PARALLEL_TASKS <= max_parallel_tasks <= MAX_WORKFLOW_TASK_MAX_PARALLEL_TASKS
            ):
                raise serializers.ValidationError(
                    {
                        "inputs": {
                            "max_parallel_tasks": (
                                f"Must be a whole number between {MIN_WORKFLOW_TASK_MAX_PARALLEL_TASKS} and "
                                f"{MAX_WORKFLOW_TASK_MAX_PARALLEL_TASKS}."
                            )
                        }
                    }
                )

    def _validate_replay_vision_action(self, inputs: dict, *, strict: bool) -> None:
        """Reject an incomplete scan setup, and a caller who couldn't run the scan themselves: editing someone
        else's workflow must not forward recordings or scanner answers the editor may not read."""
        if strict:
            try:
                analysis = inputs.get("analysis") if isinstance(inputs, dict) else None
                parse_workflow_scan_setup(analysis.get("value") if isinstance(analysis, dict) else None)
            except ObservationRequestRejected as rejected:
                raise serializers.ValidationError({"inputs": {"analysis": rejected.detail}})
        get_team = self.context.get("get_team")
        if get_team is None:
            return
        # The scan refuses a child environment on every run, so a step saved for one fails at save instead.
        if strict and get_team().parent_team_id:
            raise serializers.ValidationError(
                {"template_id": "Replay Vision is only available in the project's main environment."}
            )
        error = _replay_vision_step_error(self.context.get("request"), get_team(), inputs)
        if error is not None:
            raise serializers.ValidationError({"template_id": error})

    def _validate_add_to_static_cohort_action(self, inputs: dict, *, strict: bool) -> None:
        """The step adds people as a service, so whoever saves it must be able to edit the cohort it names.

        Runs on lenient draft saves too. The callback endpoint accepts only cohorts the saved workflow names,
        so this is the one check that guards every way to run the step."""
        cohort_id = literal_static_cohort_id(inputs)
        if cohort_id is None:
            if strict:
                raise serializers.ValidationError({"inputs": {"cohort_id": "Choose a static cohort."}})
            return
        # Someone already passed this check for a cohort the saved workflow names, so other editors can keep
        # saving the workflow.
        if cohort_id in (self.context.get("stored_static_cohort_ids") or set()):
            return
        get_team = self.context.get("get_team")
        if get_team is None:
            return
        team = get_team()
        cohort = get_cohort_ref(team_id=team.id, cohort_id=cohort_id)
        if cohort is None or cohort.deleted or not cohort.is_static:
            raise serializers.ValidationError({"inputs": {"cohort_id": "Choose a static cohort."}})

        request = self.context.get("request")
        scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
        if scopes is not None and "*" not in scopes and "cohort:write" not in scopes:
            raise serializers.ValidationError(
                {"inputs": {"cohort_id": "Adding people to a cohort needs a key with the cohort:write scope."}}
            )
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or isinstance(user, SyntheticUser):
            return
        cohort_ref = Resource(
            type=ResourceType.COHORT,
            id=str(cohort.id),
            project_id=cohort.team_id,
            created_by_id=cohort.created_by_id,
        )
        if not authorization.check(resource=cohort_ref, action=Action.EDIT, subject=Subject(user_id=user.pk)):
            raise serializers.ValidationError(
                {"inputs": {"cohort_id": "You need edit access to this cohort to add people to it."}}
            )

    def _validate_opt_out_of_messages_action(self, inputs: dict, *, strict: bool) -> None:
        """The step edits the team-wide opt-out list as a service, so whoever saves it needs the access that list needs.

        Runs on lenient draft saves too, because the callback endpoint accepts only the categories the saved
        workflow names. A draft save may keep a category that no longer exists, but never a transactional one."""
        category_id = literal_opt_out_category_id(inputs)
        if category_id is None:
            if strict:
                raise serializers.ValidationError({"inputs": {"category_id": "Choose a message category."}})
            return
        get_team = self.context.get("get_team")
        if get_team is None:
            return
        team = get_team()
        user = getattr(self.context.get("request"), "user", None)
        # Same resource-level check as the opt-out list API: access to one workflow isn't access to the team's list.
        # Someone already passed it for a category the saved workflow names, so other editors can keep saving.
        if (
            category_id not in (self.context.get("stored_opt_out_category_ids") or set())
            and user is not None
            and user.is_authenticated
            and not isinstance(user, SyntheticUser)
            and not authorization.check(
                resource=Resource(type=ResourceType.HOG_FLOW, project_id=team.id),
                action=Action.EDIT,
                subject=Subject(user_id=user.pk),
            )
        ):
            raise serializers.ValidationError(
                {"inputs": {"category_id": "You need edit access to all workflows to change the opt-out list."}}
            )
        if category_id == ALL_MARKETING_CATEGORY_ID:
            return
        try:
            category = get_category(team.id, category_id)
        except MessageCategoryMissing:
            if strict:
                raise serializers.ValidationError(
                    {"inputs": {"category_id": "This message category doesn't exist. Choose another category."}}
                )
            return
        if category.category_type != "marketing":
            raise serializers.ValidationError(
                {"inputs": {"category_id": "Transactional messages ignore opt-outs. Choose a marketing category."}}
            )

    def _validate_run_scout_action(self) -> None:
        """Save-time check for the "Run scout" step: reject it in a child environment, matching
        the runtime refusal in start_workflow_scout_run, so a broken step fails at save instead of
        on every run."""
        get_team = self.context.get("get_team")
        # No team to check against outside a request (internal re-saves) - nothing new is being
        # authored there, so there is nothing to validate.
        if get_team is None:
            return
        if get_team().parent_team_id:
            raise serializers.ValidationError(
                {"template_id": "Run scout is only available in the project's main environment."}
            )

    def _validate_classify_action(self, inputs: dict) -> None:
        data = {key: (inputs.get(key) or {}).get("value") for key in ("question", "categories", "model")}
        if data["model"] is None:
            del data["model"]
        # Reuses the endpoint's serializer so the save-time and runtime limits cannot drift apart.
        serializer = WorkflowClassificationRequestSerializer(data=data, partial=True)
        if not serializer.is_valid():
            raise serializers.ValidationError({"inputs": serializer.errors})

    def _validate_run_scout_note(self, action_id: object, inputs: object) -> None:
        """A note puts event-derived prose in front of a scout agent on every fire, so writing or
        changing one needs the same two legs as a manual run's note: the `llm_skill:write` key
        scope and skill editor access. A note already live on the step keeps validating, so a
        person without that access can still edit the rest of the workflow."""
        note = _run_scout_note(inputs)
        if not note:
            return
        if note == (self.context.get("live_run_scout_notes") or {}).get(action_id):
            return
        get_team = self.context.get("get_team")
        # No team outside a request (internal re-saves), so nothing new is being authored.
        if get_team is None:
            return
        request = self.context.get("request")
        scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
        if scopes is not None and "*" not in scopes and scopes_not_covered(scopes, ["llm_skill:write"]):
            raise serializers.ValidationError(
                {"inputs": {"note": "Adding a note to Run scout needs a key with the llm_skill:write scope."}}
            )
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or isinstance(user, SyntheticUser):
            return
        team = get_team()
        if not authorization.check(
            resource=Resource(type=ResourceType.LLM_SKILL, project_id=(team.parent_team or team).id),
            action=Action.EDIT,
            subject=Subject(user_id=user.pk),
        ):
            raise serializers.ValidationError(
                {
                    "inputs": {
                        "note": (
                            "Adding a note to Run scout requires editor access to skills, because the scout "
                            "reads it on every run. Remove the note, or ask an admin for skill editor access."
                        )
                    }
                }
            )

    def _should_skip_liquid_validation(self) -> bool:
        return bool(
            self.context.get("is_draft")
            or self.context.get("stages_draft")
            or self.context.get("utm_defaults_apply")
            or self.context.get("skip_liquid_validation")
        )

    def _liquid_validation_context(self, action_id: Any) -> dict[str, Any]:
        live_inputs, live_schema = (self.context.get("live_action_liquid_state") or {}).get(action_id, ({}, None))
        return {
            "get_team": self.context.get("get_team"),
            "skip_liquid_validation": self._should_skip_liquid_validation(),
            "_liquid_validation_deadline": self.context.setdefault(
                "_liquid_validation_deadline", monotonic() + LIQUID_VALIDATION_SAVE_BUDGET_SECONDS
            ),
            "unchanged_live_liquid_inputs": live_inputs,
            "unchanged_live_liquid_schema": live_schema,
            "workflow_id": str(
                getattr(self.context.get("instance") or getattr(self.root, "instance", None), "id", "") or ""
            ),
            "action_id": str(action_id or ""),
        }

    def _validate_sandbox_email(self, data: dict, *, strict: bool) -> dict:
        stored = self.context.get("stored_sandbox_action_ids") or set()
        validated = validate_sandbox_email_action(
            data,
            stored_sandbox_action_ids=stored,
            adoption_enabled=data.get("id") in stored or self._sandbox_adoption_enabled(),
            require_complete=strict,
            is_dwh_source=self.context.get("is_dwh_source", False),
        )
        email_input = validated.get("config", {}).get("inputs", {}).get("email")
        if isinstance(email_input, dict) and email_input.get("templating") == "liquid":
            errors = liquid_template_errors(
                [{"key": "email", "type": "native_email"}],
                {"email": email_input},
                self._liquid_validation_context(data.get("id")),
            )
            if errors:
                raise serializers.ValidationError({"inputs": errors})
        return validated

    def _sandbox_adoption_enabled(self) -> bool:
        get_team = self.context.get("get_team")
        if get_team is None:
            return True
        if "_sandbox_adoption_enabled" not in self.context:
            request = self.context.get("request")
            user = getattr(request, "user", None)
            self.context["_sandbox_adoption_enabled"] = sandbox_adoption_enabled(
                get_team(), user if isinstance(user, User) else None
            )
        return self.context["_sandbox_adoption_enabled"]

    def _stored_email_value(self, action_id: Any) -> dict | None:
        if "_stored_emails" not in self.context:
            self.context["_stored_emails"] = _stored_action_emails(
                getattr(self.root, "instance", None) or self.context.get("instance"),
                from_draft=bool(self.context.get("email_base_is_draft")),
            )
        return self.context["_stored_emails"].get(action_id) if isinstance(action_id, str) else None

    def _render_team_id(self) -> int:
        get_team = self.context.get("get_team")
        if get_team is not None:
            return get_team().id
        instance = getattr(self.root, "instance", None) or self.context.get("instance")
        return instance.team_id if instance is not None else self.context["team_id"]

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        is_draft = self.context.get("is_draft")
        # Drafts from the web builder stay lenient (incomplete graphs save fine); programmatic callers
        # (MCP/API) get full validation even on drafts so a broken or unsupported config fails at create
        # time rather than being silently stored and surfacing only at enable.
        strict = _should_validate_strictly(self.context, is_draft)

        email = _document_email_value(data)
        if email is not None:
            previous_email = self._stored_email_value(data.get("id"))
            prerendered = self.context.get("prerendered_emails")
            if prerendered is not None and _needs_document_render(email):
                # A locked write takes the render made before the lock; one that no longer matches means the
                # workflow moved in between.
                hit = prerendered.get(
                    _prerender_key(email, previous_email, self.context.setdefault("_stored_fingerprints", {}))
                )
                if hit is None:
                    raise StaleWorkflowUpdateError()
                if isinstance(hit, serializers.ValidationError):
                    raise serializers.ValidationError(hit.detail)
                rendered, size = hit
                _charge_rendered_email(self.context, size)
                email.clear()
                email.update(deepcopy(rendered))
            else:
                if not _needs_document_render(email):
                    render_document_email(email, previous_email, error_key="inputs", team_id=self._render_team_id())
                else:
                    depth_problem = email_document_size_problem(email, check_size=False)
                    if depth_problem:
                        raise serializers.ValidationError({"inputs": depth_problem})
                    rendered_documents = self.context.setdefault("_rendered_documents", {})
                    if "_document_render_count" not in self.context:
                        initial = getattr(self.root, "initial_data", None)
                        self.context["_document_render_count"] = _document_render_count(
                            initial.get("actions") if isinstance(initial, dict) else initial
                        )
                    _refuse_too_many_document_renders(self.context["_document_render_count"])
                    key = _prerender_key(email, previous_email, self.context.setdefault("_stored_fingerprints", {}))
                    if key not in rendered_documents:
                        _refuse_too_many_document_renders(len(rendered_documents) + 1)
                        _check_render_deadline(self.context)
                        try:
                            render_document_email(
                                email, previous_email, error_key="inputs", team_id=self._render_team_id()
                            )
                            size = _rendered_size(email)
                            _charge_rendered_email(self.context, size)
                            rendered_documents[key] = (deepcopy(email), size)
                        except serializers.ValidationError as error:
                            rendered_documents[key] = error
                            raise
                    else:
                        cached = rendered_documents[key]
                        if isinstance(cached, serializers.ValidationError):
                            raise serializers.ValidationError(cached.detail)
                        cached, size = cached
                        _charge_rendered_email(self.context, size)
                        email.clear()
                        email.update(deepcopy(cached))

        if data.get("type") == SANDBOX_EMAIL_ACTION_TYPE:
            return self._validate_sandbox_email(data, strict=strict)

        if data.get("type") == AB_TEST_ACTION_TYPE:
            get_team = self.context.get("get_team")

            def _ab_tests_enabled_once() -> bool:
                if "_ab_tests_enabled" not in self.context:
                    self.context["_ab_tests_enabled"] = ab_tests_enabled(self.context["get_team"]())
                return self.context["_ab_tests_enabled"]

            stored_config = (self.context.get("stored_ab_test_configs") or {}).get(data.get("id"))
            # Only publishing sets the hash, so a resent config keeps the stored one whatever it carries.
            if (
                isinstance(stored_config, dict)
                and "metrics_hash" in stored_config
                and isinstance(data.get("config"), dict)
            ):
                data["config"] = {**data["config"], "metrics_hash": stored_config["metrics_hash"]}
            validate_ab_test_step(
                data,
                # Outside a request (internal re-saves) nothing new is authored, and a stored step keeps
                # saving when the flag is dialled down.
                unchanged=get_team is None or (stored_config is not None and stored_config == data.get("config")),
                published=isinstance(stored_config, dict) and "experiment_id" in stored_config,
                enabled=_ab_tests_enabled_once,
                team_id=get_team().id if get_team else None,
                check_copy_access=lambda experiment_id, created_by_id: _refuse_copy_without_experiment_access(
                    self.context, self.context["get_team"](), experiment_id, created_by_id
                ),
            )
            # Only a conversion test reads a goal, so any other test stores none.
            if data["config"].get("metric") != HogFlowABTestMetric.CONVERSION:
                data["config"].pop("goal", None)
            elif data["config"].get("goal") is not None:
                goal = HogFlowConversionSerializer(data=data["config"]["goal"])
                if not goal.is_valid():
                    raise serializers.ValidationError({"config": {"goal": goal.errors}})
                data["config"]["goal"] = goal.validated_data
                if not data["config"]["goal"].get("window"):
                    data["config"]["goal"]["window"] = AB_TEST_DEFAULT_GOAL_WINDOW
                # Nothing runs a goal's bytecode, and keeping a client's would let a later reader trust it.
                for entry in data["config"]["goal"].get("events") or []:
                    if isinstance(entry.get("filters"), dict):
                        # The goal editor reads these events, and a non-list or a null entry crashes it.
                        events = entry["filters"].get("events")
                        if events is not None and not (
                            isinstance(events, list) and all(isinstance(event, dict) for event in events)
                        ):
                            raise serializers.ValidationError({"config": {"goal": "Each goal needs a list of events."}})
                        entry["filters"].pop("bytecode", None)
                        entry["filters"].pop("bytecode_contract", None)
            # The web builder saves a goal mid-edit, and publish checks what the goal matches.
            if strict:
                refuse_empty_conversion_goal(data["config"])
            return data

        trigger_is_function = False
        if data.get("type") == "trigger":
            if data.get("config", {}).get("type") in ["webhook", "manual", "tracking_pixel"]:
                trigger_is_function = True
            elif data.get("config", {}).get("type") == "event":
                filters = data.get("config", {}).get("filters", {})
                if filters is not None and not isinstance(filters, dict):
                    raise serializers.ValidationError({"filters": "Filters must be a dictionary."})
                filters = filters or {}
                # Move filter_test_accounts into filters for bytecode compilation
                if data.get("config", {}).get("filter_test_accounts") is not None:
                    filters["filter_test_accounts"] = data["config"].pop("filter_test_accounts")
                if filters:
                    serializer = HogFunctionFiltersSerializer(data=filters, context=self.context)
                    if not strict:
                        if serializer.is_valid():
                            data["config"]["filters"] = serializer.validated_data
                        else:
                            _strip_client_compiled_filter_keys(filters)
                    else:
                        serializer.is_valid(raise_exception=True)
                        # The builder refuses this; the API and MCP paths did not. Stored without a
                        # target the trigger has no bytecode and fails on every event, or compiles to
                        # match-all once the serializer drops what its source does not support. A
                        # draft is not running yet, so an agent can still build the flow up in steps.
                        if not is_draft and not _event_trigger_targets_something(serializer.validated_data):
                            raise serializers.ValidationError({"filters": _EVENT_TRIGGER_NEEDS_A_TARGET})
                        data["config"]["filters"] = serializer.validated_data
                elif not is_draft:
                    raise serializers.ValidationError({"filters": _EVENT_TRIGGER_NEEDS_A_TARGET})
            elif data.get("config", {}).get("type") == "cohort":
                if strict:
                    self._validate_cohort_trigger(data)
            elif data.get("config", {}).get("type") == "batch":
                filters = data.get("config", {}).get("filters", {})
                if strict:
                    if not filters:
                        raise serializers.ValidationError({"filters": "Filters are required for batch triggers."})
                    if not isinstance(filters, dict):
                        raise serializers.ValidationError({"filters": "Filters must be a dictionary."})
                    properties = filters.get("properties", None)
                    if properties is not None and not isinstance(properties, list):
                        raise serializers.ValidationError({"filters": {"properties": "Properties must be an array."}})
                if strict and isinstance(filters, dict):
                    audience_type = filters.get("audience_type")
                    if audience_type not in (None, "persons", "accounts"):
                        raise serializers.ValidationError(
                            {"filters": {"audience_type": "Must be 'persons' or 'accounts'."}}
                        )
                    # The audience targets who a person/account is (properties / cohort membership), not what
                    # they did. Event/action filters are silently dropped by the person-based blast radius
                    # (resolving to "everyone"), so reject them outright — same rejection as a behavioral
                    # cohort below.
                    if filters.get("events") or filters.get("actions"):
                        raise serializers.ValidationError(
                            {
                                "filters": (
                                    "Batch trigger audiences can't filter on event behavior. Use person "
                                    "properties or a static/property-based cohort, or an event trigger for "
                                    "behavioral targeting."
                                )
                            }
                        )
                    if audience_type == "accounts":
                        team = self.context["get_team"]()
                        if get_account_group_type_name(team.id) is None:
                            raise serializers.ValidationError(
                                {
                                    "filters": (
                                        "Configure a customer analytics account group type before using "
                                        "an account audience."
                                    )
                                }
                            )
                        # Resolution runs under a service principal, so account access is
                        # enforced here, when a person configures the audience.
                        request = self.context.get("request")
                        user = getattr(request, "user", None)
                        if (
                            user is not None
                            and user.is_authenticated
                            and not isinstance(user, SyntheticUser)
                            and not authorization.check(
                                resource=Resource(type=ResourceType.ACCOUNT, project_id=team.id),
                                action=Action.VIEW,
                                subject=Subject(user_id=user.pk),
                            )
                        ):
                            raise serializers.ValidationError(
                                {"filters": "You do not have access to customer analytics accounts."}
                            )
                        parse_account_audience_filters(filters)
                    else:
                        stored_filters = (self.context.get("stored_batch_audience_filters") or {}).get(data.get("id"))
                        if filters != stored_filters:
                            reject_unusable_audience_conditions(self.context["get_team"](), filters)
                        self._reject_behavioral_cohorts_in_audience(filters, allow_realtime=True)
            elif data.get("config", {}).get("type") == "api":
                # A transactional email's trigger: the authenticated send endpoint runs the workflow once
                # per call, so the trigger has nothing to configure.
                pass
            elif data.get("config", {}).get("type") == "schedule":
                # The schedule definition lives on a separate HogFlowSchedule row, but a schedule trigger
                # resolves the same offline audience as batch — guard its cohort refs the same way.
                if strict:
                    filters = data.get("config", {}).get("filters", {})
                    if isinstance(filters, dict):
                        self._reject_behavioral_cohorts_in_audience(filters, allow_realtime=False)
            elif data.get("config", {}).get("type") in DATA_WAREHOUSE_TRIGGER_TYPES:
                # Warehouse-triggered workflows are person-less ("row-scoped"): one workflow run
                # per synced row, filtering only against the row payload. The table_name must match
                # the string the Python CDPProducer emits — dot-notated for a source table, the
                # saved query's own name for a materialized view — so producer gating and trigger
                # config use identical strings.
                config = data.get("config", {})
                trigger_type = config.get("type")
                table_name = config.get("table_name")
                if not is_draft and (not table_name or not isinstance(table_name, str)):
                    raise serializers.ValidationError(
                        {"table_name": "A data warehouse table name is required for this trigger."}
                    )

                # Compile the row-property filters to bytecode so the executor can evaluate them.
                # We force the warehouse source so only row properties are considered.
                filters = config.get("filters", {}) or {}
                if not isinstance(filters, dict):
                    raise serializers.ValidationError({"filters": "Filters must be a dictionary."})
                filters["source"] = trigger_type
                serializer = HogFunctionFiltersSerializer(data=filters, context=self.context)
                if is_draft:
                    if serializer.is_valid():
                        data["config"]["filters"] = serializer.validated_data
                    else:
                        _strip_client_compiled_filter_keys(filters)
                else:
                    serializer.is_valid(raise_exception=True)
                    data["config"]["filters"] = serializer.validated_data
            elif data.get("config", {}).get("type") == "internal-event":
                filters = data.get("config", {}).get("filters", {}) or {}
                if not isinstance(filters, dict):
                    raise serializers.ValidationError({"filters": "Filters must be a dictionary."})
                filters["source"] = "internal-events"
                # HogFunctionFiltersSerializer below rejects a non-list events with a 400. Guard the
                # scan so a malformed value (null, a number) reaches that check instead of raising
                # TypeError here, which would escape DRF and 500 the request.
                events = filters.get("events")
                # Starting a workflow needs only hog_flow:write, while the events on this stream
                # carry data their own products gate behind narrower scopes. Allowlist rather than
                # blocklist, so a newly emitted internal event is unreachable until someone decides
                # it is safe to expose.
                disallowed = sorted(
                    {
                        event["id"]
                        for event in (events if isinstance(events, list) else [])
                        if isinstance(event, dict)
                        and isinstance(event.get("id"), str)
                        and event["id"] not in WORKFLOW_SAFE_INTERNAL_EVENTS
                    }
                )
                if disallowed:
                    raise serializers.ValidationError(
                        {
                            "filters": f"These events cannot trigger a workflow: {', '.join(disallowed)}. "
                            "They belong to another product, which controls who can read them."
                        }
                    )

                def _subscribes_to(event_id: str) -> bool:
                    return isinstance(events, list) and any(
                        isinstance(event, dict) and event.get("id") == event_id for event in events
                    )

                # Each internal event keeps the scoping invariant its own product needs. Without it
                # the trigger fires on everything that product emits, for every workspace it reaches.
                if _subscribes_to("$slack_message_received"):
                    _normalize_slack_channel_filters(filters)
                    if not is_draft and not _has_slack_channel_filter(filters):
                        raise serializers.ValidationError(
                            {
                                "filters": "Pick a Slack channel for this trigger. Without one it runs on every message in every channel the Slack bot is in."
                            }
                        )
                if _subscribes_to("$github_event_received"):
                    _normalize_github_repository_filters(filters)
                    if not is_draft and not _has_exact_string_filter(filters, "repository"):
                        raise serializers.ValidationError(
                            {
                                "filters": "Pick a repository for this trigger. Without one it runs on every delivery from every repository the GitHub app is installed on."
                            }
                        )
                    if not is_draft and not _has_exact_string_filter(filters, "event_type"):
                        raise serializers.ValidationError(
                            {"filters": "Pick at least one event, or the trigger will never fire."}
                        )
                serializer = HogFunctionFiltersSerializer(data=filters, context=self.context)
                serializer.is_valid(raise_exception=True)
                data["config"]["filters"] = serializer.validated_data
            else:
                if strict:
                    raise serializers.ValidationError({"config": "Invalid trigger type"})

        if "function" in data.get("type", "") or trigger_is_function:
            config = data.setdefault("config", {})
            template_id = config.get("template_id", "")
            fixed_template_id = STEP_TYPE_TEMPLATE_IDS.get(data.get("type", ""))
            if fixed_template_id:
                template_id = _apply_fixed_template_id(config, template_id, fixed_template_id, strict=strict)
            _refuse_a_non_boolean_run_link_tag([data])
            if data.get("type") == "function_email":
                if "click_tracking_enabled" in config:
                    click_tracking = config["click_tracking_enabled"]
                    if click_tracking is None:
                        config.pop("click_tracking_enabled")
                    elif not isinstance(click_tracking, bool):
                        raise serializers.ValidationError({"config": {"click_tracking_enabled": "Must be a boolean."}})
            # After the fixed-id coercion, so a library UUID sent as template_id (the dominant
            # authoring mistake) lands in template_uuid first and still gets materialized.
            if data.get("type") == "function_email" and config.get("template_uuid"):
                # get_team is absent when the serializer runs outside a request (internal
                # re-saves, direct construction) - no team to resolve against, so skip.
                get_team = self.context.get("get_team")
                if get_team is not None:
                    _apply_email_template_content(config, get_team(), strict, self.context)
            # Before template resolution, because a lenient save of a gated or unknown template skips input
            # validation but still stores the cohort ID that the callback later trusts.
            if data.get("type") == "function" and template_id == ADD_TO_STATIC_COHORT_TEMPLATE_ID:
                self._validate_add_to_static_cohort_action(config.get("inputs") or {}, strict=strict)
            if data.get("type") == "function" and template_id == OPT_OUT_OF_MESSAGES_TEMPLATE_ID:
                self._validate_opt_out_of_messages_action(config.get("inputs") or {}, strict=strict)
            template = get_function_template_schema(template_id)
            gating_flag = FLAG_GATED_TEMPLATE_IDS.get(template_id)
            already_stored = data.get("id") in (self.context.get("stored_gated_template_action_ids") or set())
            if template is not None and gating_flag is not None and not already_stored:
                # Outside a request (internal re-saves, direct construction) there is no team to
                # evaluate the flag against, and the flow was already allowed to hold this step.
                get_team = self.context.get("get_team")
                if get_team is not None and not gated_template_enabled(gating_flag, get_team()):
                    template = None
            if not template:
                if strict:
                    raise serializers.ValidationError({"template_id": _describe_unknown_template(data, template_id)})
            else:
                input_schema = template.inputs_schema
                inputs = data.get("config", {}).get("inputs", {})
                if template_id == STEP_TYPE_TEMPLATE_IDS["function_push"]:
                    _fill_default_push_title(inputs, input_schema)

                function_inputs_context = {
                    "function_type": template.type,
                    "in_workflow": True,
                    "is_dwh_source": self.context.get("is_dwh_source", False),
                    # The existing (decrypted) secret inputs for this action, so a resent
                    # {"secret": true} marker recovers the stored value instead of wiping it.
                    "encrypted_inputs": (self.context.get("existing_encrypted_inputs") or {}).get(data.get("id")) or {},
                    # Team plus this action's stored sender override, so a literal custom
                    # sender address is checked against the integration's verified domain at
                    # save time, while an unchanged stored value is grandfathered.
                    "get_team": self.context.get("get_team"),
                    "existing_email_from": (self.context.get("existing_action_email_from") or {}).get(data.get("id")),
                    "live_email_from": (self.context.get("live_action_email_from") or {}).get(data.get("id")),
                    # Request-scoped: a drip sequence's steps share senders, and the actions
                    # list validates one action at a time (mirrors _message_template_cache).
                    "email_integration_domain_cache": self.context.setdefault("_email_integration_domain_cache", {}),
                    **self._liquid_validation_context(data.get("id")),
                }
                function_config_serializer = HogFlowConfigFunctionInputsSerializer(
                    data={
                        "inputs_schema": input_schema,
                        "inputs": inputs,
                    },
                    context=function_inputs_context,
                )

                if not strict:
                    reject_new_non_email_senders(input_schema, inputs, function_inputs_context)
                    if function_config_serializer.is_valid():
                        data["config"]["inputs"] = function_config_serializer.validated_data["inputs"]
                    else:
                        recover_or_drop_masked_inputs(
                            inputs,
                            {schema["key"] for schema in (input_schema or []) if schema.get("secret")},
                            (self.context.get("existing_encrypted_inputs") or {}).get(data.get("id")) or {},
                        )
                else:
                    function_config_serializer.is_valid(raise_exception=True)
                    data["config"]["inputs"] = function_config_serializer.validated_data["inputs"]

                if not is_draft:
                    _reject_empty_required_lists(input_schema, data["config"].get("inputs") or {})
                if strict and template_id == _CREATE_TASK_TEMPLATE_ID:
                    self._validate_create_task_action(data["config"]["inputs"])
                if strict and template_id == _RUN_SCOUT_TEMPLATE_ID:
                    self._validate_run_scout_action()
                if strict and template_id == _CLASSIFY_TEMPLATE_ID:
                    self._validate_classify_action(data["config"]["inputs"])
                if strict and template_id == STEP_TYPE_TEMPLATE_IDS["function_push"]:
                    _validate_push_action(data["config"]["inputs"])
                if template_id == _REPLAY_VISION_TEMPLATE_ID:
                    self._validate_replay_vision_action(data["config"].get("inputs") or {}, strict=strict)
                if template_id == _RUN_SCOUT_TEMPLATE_ID:
                    self._validate_run_scout_note(data.get("id"), data["config"].get("inputs"))

        # Branch types fan out via 'branch' edges indexed into these arrays; a node stored without
        # its array crashes the editor panel and assigns nothing at runtime. Presence is only
        # enforceable here (the config field is a lenient JSONField), so strict callers fail at
        # write time. Web drafts stay lenient for mid-edit saves.
        if strict:
            branch_array_keys = {"conditional_branch": "conditions", "random_cohort_branch": "cohorts"}
            branch_key = branch_array_keys.get(data.get("type", ""))
            if branch_key is not None and not isinstance(data.get("config", {}).get(branch_key), list):
                shape = (
                    "{conditions: [{filters: {properties: [...]}}, ...]}"
                    if branch_key == "conditions"
                    else "{cohorts: [{percentage: <number>, name?: <string>}, ...]}"
                )
                raise serializers.ValidationError(
                    {
                        "config": (
                            f"{data.get('type')} requires a '{branch_key}' array: {shape}. "
                            f"Entry N pairs with the 'branch' edge with index N."
                        )
                    }
                )
            if branch_key == "cohorts":
                # A cohort without a numeric percentage contributes NaN to the runtime's cumulative
                # sum, silently routing every person to the last cohort instead of splitting.
                for cohort in data["config"]["cohorts"]:
                    if not isinstance(cohort, dict) or not isinstance(cohort.get("percentage"), (int, float)):
                        raise serializers.ValidationError(
                            {
                                "config": (
                                    "Each cohorts entry must be an object with a numeric 'percentage', "
                                    "e.g. {cohorts: [{percentage: 50, name: 'A'}, {percentage: 50, name: 'B'}]}."
                                )
                            }
                        )

        conditions = data.get("config", {}).get("conditions", [])

        single_condition = data.get("config", {}).get("condition", None)
        if conditions and single_condition:
            if strict:
                raise serializers.ValidationError({"config": "Cannot specify both 'conditions' and 'condition' fields"})
        if single_condition:
            conditions = [single_condition]

        is_conditional_branch = data.get("type") == "conditional_branch"
        if conditions:
            for condition in conditions:
                filters = condition.get("filters")
                # Stripped up front: a lenient draft keeps event filters here without validating them.
                _strip_client_compiled_filter_keys(filters)
                if filters is None:
                    # A conditional_branch condition without a 'filters' wrapper (e.g. a bare {properties: [...]})
                    # has nothing to compile, so it silently becomes always-false and the branch never matches.
                    # Reject it for strict callers with a fixable message; web-builder drafts stay lenient
                    # (incomplete mid-edit). wait_until_condition waits on `events` instead, so a null condition
                    # filter is legitimate there — only enforce this for conditional_branch.
                    if strict and is_conditional_branch:
                        raise serializers.ValidationError(
                            {
                                "config": (
                                    "Each conditional_branch condition must wrap its filters in a 'filters' key, e.g. "
                                    "{conditions: [{filters: {properties: [...]}}]} (same shape as a trigger's "
                                    "filters). A condition without 'filters' compiles to always-false and never matches."
                                )
                            }
                        )
                    continue
                if "events" in filters:
                    if strict:
                        raise serializers.ValidationError("Event filters are not allowed in conditionals")
                else:
                    already_stored = _branch_condition_already_stored(data, condition, self.context)
                    cohorts_supported = (
                        is_conditional_branch
                        and (bool(filter_cohort_ids(filters)) or bool(filter_action_ids(filters)))
                        and (already_stored or self._cohort_conditions_enabled())
                    )
                    uses_filter_groups = (
                        is_conditional_branch
                        and isinstance(filters, dict)
                        and is_property_group(filters.get("properties"))
                    )
                    groups_already_stored = _branch_condition_already_stored(
                        data, condition, self.context, "stored_grouped_branch_conditions"
                    )
                    # Refused on lenient web drafts too: a draft that kept the group would count as
                    # already stored on activation and slip past the flag.
                    if uses_filter_groups and not (groups_already_stored or self._condition_filter_groups_enabled()):
                        raise serializers.ValidationError(
                            {"config": "Filter groups in branch conditions aren't available for this organization."}
                        )
                    filters_serializer_class = (
                        HogFlowConditionFiltersSerializer if uses_filter_groups else HogFunctionFiltersSerializer
                    )
                    serializer = filters_serializer_class(
                        data=filters,
                        context={**self.context, "cohort_membership_supported": True}
                        if cohorts_supported
                        else self.context,
                    )
                    if not strict:
                        if serializer.is_valid():
                            condition["filters"] = serializer.validated_data
                    else:
                        serializer.is_valid(raise_exception=True)
                        condition["filters"] = serializer.validated_data

        if data.get("type") == "wait_until_condition":
            config = data.get("config")
            if isinstance(config, dict) and config.get("condition") is None:
                # The visual editor seeds every wait node with a condition object ({filters: null}) and
                # StepWaitUntilCondition assumes it's present. MCP/API callers can author an events-only
                # wait with no condition; default it so the stored shape matches what the editor renders.
                # An empty condition is ignored at runtime (isEvaluableCondition), so this is behaviour-neutral.
                config["condition"] = {"filters": None}
            wait_events = data.get("config", {}).get("events") or []
            # Drop "events to wait for" entries that target neither events nor actions. An empty
            # event filter compiles to always-true bytecode, which would wake the job on every
            # incoming event and bypass the property condition. The UI can leave such an entry
            # behind when the last event is removed; "nothing targeted" must mean "nothing wakes
            # this", not "everything". Action-based entries (events empty, actions set) are kept.
            wait_events = [ec for ec in wait_events if _event_config_has_event_or_action(ec)]
            data["config"]["events"] = wait_events
            for event_config in wait_events:
                filters = event_config.get("filters")
                if filters is not None:
                    serializer = HogFunctionFiltersSerializer(data=filters, context=self.context)
                    if not strict:
                        if serializer.is_valid():
                            event_config["filters"] = serializer.validated_data
                        else:
                            _strip_client_compiled_filter_keys(filters)
                    else:
                        serializer.is_valid(raise_exception=True)
                        event_config["filters"] = serializer.validated_data
            if strict and not _wait_condition_already_stored(data, self.context):
                _reject_clock_based_wait(data["config"], self.context["get_team"]())
            max_wait_duration = data.get("config", {}).get("max_wait_duration")
            # Absent or empty never reaches the parser: conditional_branch.ts skips the re-park and
            # continues to the next action, so only a value the parser sees needs the format. It does
            # not wait indefinitely, whatever the field name suggests. Test emptiness rather than
            # truthiness, because {} and [] are falsy here and truthy in the worker, which would hand
            # the parser a container and throw on every run.
            if strict and max_wait_duration not in (None, "") and not is_duration(max_wait_duration):
                raise serializers.ValidationError({"config": duration_error("max_wait_duration")})
            # Checked on lenient saves too: the builder caps the field, so only an over-cap value from
            # another client lands here, and grandfathering stored values relies on every write being checked.
            _reject_over_cap_duration(data, "max_wait_duration", self.context)

        if (
            is_conditional_branch
            and strict
            and data.get("config", {}).get("delay_duration") not in (None, "")
            and not _branch_delay_duration_already_stored(data, self.context)
        ):
            # The worker borrows this name to carry a wait's ceiling once a wait is normalised into a
            # branch, which is why it used to be accepted here. A branch never parks, so a value set
            # on one does nothing.
            raise serializers.ValidationError(
                {
                    "config": (
                        "delay_duration is not supported on conditional_branch. "
                        "To wait for a condition to become true, use a wait step."
                    )
                }
            )

        if data.get("type") == "delay":
            self._validate_delay(data, strict)

        if strict and data.get("type") == "wait_until_time_window":
            day = (data.get("config") or {}).get("day")
            stored_days = self.context.get("stored_time_window_days") or {}
            if data.get("id") not in stored_days or stored_days[data.get("id")] != day:
                _reject_unmatchable_time_window_days(day)

        return data

    def _validate_delay(self, data: dict, strict: bool) -> None:
        """A delay waits either a fixed span or until a date carried by the person or event, never both."""
        config = data.get("config") or {}
        delay_until = config.get("delay_until")

        if delay_until is None:
            if strict and not is_duration(config.get("delay_duration")):
                raise serializers.ValidationError({"config": duration_error("delay_duration")})
            _reject_over_cap_duration(data, "delay_duration", self.context)
            return

        if config.get("delay_duration"):
            raise serializers.ValidationError(
                {"config": "A delay takes either delay_duration or delay_until, not both."}
            )
        if not isinstance(delay_until, dict):
            raise serializers.ValidationError({"config": "delay_until must be an object with an 'expression'."})

        # Client bytecode is dropped on every path, strict or not, as the executor runs whatever it finds.
        stored = {k: v for k, v in delay_until.items() if k not in ("bytecode", "bytecode_error")}
        data["config"]["delay_until"] = stored
        # Checked before the half-configured draft return, because a stored value is exempt from this check later.
        _reject_over_cap_duration(data, "max_delay_duration", self.context)

        expression = delay_until.get("expression")
        if not isinstance(expression, str) or not expression.strip():
            if strict:
                raise serializers.ValidationError({"config": "delay_until.expression is required and must be SQL."})
            # The builder writes the mode before the date is picked, so a draft can legitimately be
            # half-configured. Nothing further is checkable without an expression.
            return

        offset = delay_until.get("offset")
        if strict and offset is not None and not is_signed_duration(offset):
            raise serializers.ValidationError(
                {
                    "config": (
                        "delay_until.offset must be a duration string, optionally signed "
                        "(e.g. '-1d' for a day before the date, '2h' for two hours after)."
                    )
                }
            )

        max_delay_duration = config.get("max_delay_duration")
        if strict and max_delay_duration is not None and not is_duration(max_delay_duration):
            raise serializers.ValidationError({"config": duration_error("max_delay_duration")})

        use_person_timezone = delay_until.get("use_person_timezone")
        if strict and use_person_timezone is not None and not isinstance(use_person_timezone, bool):
            # The executor only checks whether this is truthy, so a string like "no" would switch the
            # person's timezone on rather than off.
            raise serializers.ValidationError({"config": "delay_until.use_person_timezone must be true or false."})

        # An unknown zone would silently fall back to UTC in the executor, which is the wrong local day
        # for most of the world - the mistake this setting exists to prevent.
        for field in ("timezone", "fallback_timezone"):
            value = delay_until.get(field)
            if not strict or value is None:
                continue
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                raise serializers.ValidationError(
                    {"config": f"delay_until.{field} must be an IANA timezone name, e.g. 'Europe/Berlin'."}
                )

        # Compiled here rather than trusted from the client. Compiling also surfaces a broken expression
        # at save time instead of at the first run that reaches it.
        try:
            stored["bytecode"] = create_bytecode(
                parse_expr(expression), context=HogQLContext(team_id=self.context["get_team"]().id)
            ).bytecode
        except Exception as e:
            if strict:
                raise serializers.ValidationError({"config": f"delay_until.expression could not be read as SQL: {e}"})


@extend_schema_field(HogFlowFiltersSerializer)
class HogFlowConversionEventFiltersField(serializers.JSONField):
    # Schema-typed as HogFunctionFilters for codegen, but runtime-lenient: drafts may hold invalid
    # filters, and HogFlowSerializer.validate compiles/validates these with draft leniency.
    def to_internal_value(self, data: Any) -> Any:
        # An empty value targets nothing, and the conversion compile drops its entry.
        if data and not isinstance(data, dict):
            raise serializers.ValidationError("Expected an object of filters.")
        return super().to_internal_value(data)


class HogFlowConversionEventSerializer(serializers.Serializer):
    filters = HogFlowConversionEventFiltersField(
        help_text=(
            "Event/action filters for this conversion event, same shape as trigger filters: "
            "{events: [{id, name, type: 'events', properties?: [<cond>]}], actions?: [...], "
            "properties?: [<cond>]}. bytecode is compiled server-side."
        )
    )


MAX_CONVERSION_WINDOW_MINUTES = 365 * 24 * 60


class HogFlowConversionSerializer(serializers.Serializer):
    filters = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text=(
            "Property-based conversion conditions, as an ARRAY of property filters: "
            "[{key, value, operator, type: event|person|group}, ...]. Event-based goals do NOT go here — "
            "put them in 'events'. Empty array = any event within the window converts."
        ),
    )
    events = serializers.ListField(
        child=HogFlowConversionEventSerializer(),
        required=False,
        help_text="Event-based conversion goals: [{filters: {events: [{id, name, type: 'events'}], ...}}].",
    )
    window = serializers.RegexField(
        regex=DURATION_PATTERN,
        # A real window is a handful of characters ('365d', '31536000s'); the cap keeps the regex and the
        # float parse off arbitrarily long input and flows a bound into the generated client schemas.
        max_length=32,
        required=False,
        allow_null=True,
        help_text=(
            "How long after entering the workflow a conversion still counts, as a duration string: "
            "'7d', '12h', '30m', '45s'. Same form the delay steps use. Must be longer than zero, "
            "and at most '365d'. Omit it to use the default of 90 days."
        ),
    )
    # Not DRF read_only: drf-spectacular puts readOnly fields in the component's `required` list
    # (shared by request and response schemas), which would make generated write schemas demand a
    # server-computed field. Instead it's optional here and stripped in to_internal_value, so a
    # client-supplied value still never reaches validated_data.
    bytecode = serializers.JSONField(
        required=False, allow_null=True, help_text="Compiled server-side from 'filters'. Do not set; ignored if sent."
    )

    def validate_window(self, value: str | None) -> str | None:
        if value is None:
            return value
        minutes = duration_minutes(value)
        # A zero window measures nothing. The worker cannot honor it either, so it would fall back to
        # the default and give the workflow a 90-day window nobody asked for.
        if minutes is None or minutes <= 0:
            raise serializers.ValidationError("The conversion window must be longer than zero.")
        if minutes > MAX_CONVERSION_WINDOW_MINUTES:
            raise serializers.ValidationError("The conversion window cannot be longer than 365d.")
        return value

    def to_internal_value(self, data):
        # bytecode is server-computed; never trust a client-supplied value (the matcher executes it).
        if isinstance(data, dict) and "bytecode" in data:
            data = {k: v for k, v in data.items() if k != "bytecode"}
        # Legacy shape guard (mirrors the one-time backfill in migration 0009): some clients sent an
        # event-based goal as an object in 'filters' (e.g. {"events": [...], "source": "events"}).
        # That belongs in 'events' — relocate it before field validation so the old shape is still
        # accepted and compiled (filters only takes an array of property conditions) instead of 400ing.
        # A non-list 'events' is left in place for the field to refuse with a 400.
        if (
            isinstance(data, dict)
            and isinstance(data.get("filters"), dict)
            and data["filters"].get("events")
            and isinstance(data.get("events") or [], list)
        ):
            data = {**data, "events": [*(data.get("events") or []), {"filters": data["filters"]}], "filters": []}
        return super().to_internal_value(data)

    def to_representation(self, value):
        # Pass stored JSON through untouched — rows written before the 'events' slot existed may hold
        # legacy shapes (object in 'filters') that field-level coercion would mangle on read.
        return value


class HogFlowScheduleSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    rrule = serializers.CharField(
        help_text=(
            "iCalendar RRULE string (e.g. 'FREQ=DAILY;INTERVAL=1'). Must produce occurrences at most once per hour."
        )
    )
    starts_at = serializers.DateTimeField(help_text="ISO 8601 datetime the schedule starts from.")
    timezone = serializers.CharField(
        max_length=64, required=False, help_text="IANA timezone for interpreting the RRULE (default 'UTC')."
    )
    variables = serializers.JSONField(
        required=False, help_text="Variable value overrides merged with the workflow defaults on each run."
    )
    status = serializers.ChoiceField(
        choices=HogFlowScheduleStatus.choices,
        read_only=True,
        help_text="active, paused, or completed (set once the RRULE's COUNT/UNTIL is exhausted).",
    )
    next_run_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="Next scheduled fire time, computed by the scheduler."
    )
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)

    def validate(self, data):
        # For partial updates, fall back to instance values
        instance = self.instance
        rrule_str = data.get("rrule", getattr(instance, "rrule", None))
        starts_at = data.get("starts_at", getattr(instance, "starts_at", None))
        timezone_str = data.get("timezone", getattr(instance, "timezone", "UTC"))

        if not rrule_str:
            raise serializers.ValidationError({"rrule": "RRULE string is required."})

        if "rrule" in data:
            try:
                validate_rrule(rrule_str)
            except (ValueError, TypeError) as e:
                logger.warning("Invalid RRULE encountered during validation", rrule=rrule_str, error=str(e))
                raise serializers.ValidationError({"rrule": "Invalid RRULE."})

        if not starts_at:
            raise serializers.ValidationError({"starts_at": "Start date is required."})

        try:
            sample = compute_next_occurrences(rrule_str, starts_at, timezone_str=timezone_str, count=2)
        except (KeyError, ValueError):
            raise serializers.ValidationError({"timezone": "Invalid or unknown timezone."})

        if len(sample) == 0:
            raise serializers.ValidationError({"rrule": "Schedule produces no future occurrences."})
        if len(sample) == 2 and (sample[1] - sample[0]) < timedelta(hours=1):
            raise serializers.ValidationError({"rrule": "Schedules must run at most once per hour."})

        return data


class SendCalendarQuerySerializer(serializers.Serializer):
    start = serializers.DateTimeField(help_text="Start of the shown range, inclusive, as an ISO 8601 datetime.")
    end = serializers.DateTimeField(
        help_text=(
            f"End of the shown range, exclusive, as an ISO 8601 datetime. At most {SEND_CALENDAR_MAX_RANGE_DAYS} "
            "days after start."
        )
    )
    ids = serializers.CharField(
        required=False,
        help_text=f"Comma-separated workflow IDs, at most {MAX_LISTED_IDS}. Only these workflows are returned.",
    )

    def validate_ids(self, value: str) -> list[uuid_mod.UUID]:
        return parse_id_list(value, name="ids", parse=uuid_mod.UUID) or []

    def validate(self, data: dict) -> dict:
        if data["end"] <= data["start"]:
            raise serializers.ValidationError({"end": "End must be after start."})
        if data["end"] - data["start"] > timedelta(days=SEND_CALENDAR_MAX_RANGE_DAYS):
            raise serializers.ValidationError(
                {"end": f"The range can be at most {SEND_CALENDAR_MAX_RANGE_DAYS} days long."}
            )
        return data


class SendCalendarBatchJobSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="ID of the batch run.")
    status = serializers.ChoiceField(
        choices=HogFlowBatchJobState.choices, read_only=True, help_text=BATCH_RUN_STATUS_HELP_TEXT
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the batch run started.")


class SendCalendarFlowSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="ID of the workflow.")
    name = serializers.CharField(read_only=True, allow_null=True, help_text="Name of the workflow.")
    origin_product = serializers.ChoiceField(
        choices=HogFlowOriginProduct.choices,
        read_only=True,
        allow_null=True,
        help_text="The product surface that owns the workflow, such as broadcasts. Null for a plain workflow.",
    )
    created_by = UserBasicSerializer(read_only=True, allow_null=True, help_text="User who created the workflow.")
    user_access_level = serializers.CharField(
        read_only=True, allow_null=True, help_text="The reader's access level on the workflow."
    )
    trigger_type = serializers.CharField(read_only=True, help_text="The trigger type: batch or schedule.")
    audience_properties = serializers.ListField(
        child=serializers.DictField(),
        read_only=True,
        help_text="The property filters of a batch trigger's audience. Empty for a schedule trigger.",
    )
    audience_type = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="persons or accounts for a batch trigger's audience. Null when the trigger does not set it.",
    )
    email_to = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="The 'To' address of the first email step. A schedule trigger has no audience, so it sends here.",
    )
    message_category_id = serializers.CharField(
        read_only=True, allow_null=True, help_text="ID of the message category of the first email step."
    )
    schedules = HogFlowScheduleSerializer(
        many=True, read_only=True, help_text="The schedules that still have sends to come."
    )
    batch_jobs = SendCalendarBatchJobSerializer(
        many=True, read_only=True, help_text="The batch runs that started inside the requested range."
    )


class HogFlowRunRequestSerializer(serializers.Serializer):
    variables = serializers.DictField(
        child=serializers.JSONField(allow_null=True, help_text="Override value for one workflow variable."),
        required=False,
        default=dict,
        help_text="Variable value overrides, merged with the workflow's own variable defaults for this run only.",
    )


class HogFlowRunResponseSerializer(serializers.Serializer):
    status = serializers.CharField(help_text="'queued' once the invocation has been queued for execution.")
    invocation_id = serializers.CharField(help_text="ID of the queued hog flow invocation.")


# Same window the GitHub webhook delivery dedup uses (posthog/urls.py) — long enough to cover a
# client retrying a slow or timed-out call well after the fact.
HOG_FLOW_RUN_IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
HOG_FLOW_RUN_IDEMPOTENCY_IN_PROGRESS = "in_progress"


def _hog_flow_run_idempotency_cache_key(team_id: int, hog_flow_id: str, idempotency_key: str) -> str:
    return f"hog_flow_run_idempotency:{team_id}:{hog_flow_id}:{idempotency_key}"


def _email_sending_rates(sent: int, bounced: int, complained: int) -> dict[str, float | int]:
    # Sends are counted at send time but bounces/complaints at webhook time, so feedback arriving
    # just inside the window for sends just outside it can push the ratio past 1 (worst case: a
    # workflow that recently stopped sending, with trailing feedback from a prior blast). Clamp to
    # 100% — the counter metrics can't attribute feedback to its send date, and past 100% the
    # number stops meaning anything.
    return {
        "bounce_rate": min(1.0, bounced / sent) if sent else 0.0,
        "complaint_rate": min(1.0, complained / sent) if sent else 0.0,
        "emails_sent": sent,
    }


@frozen
class IspDomains:
    """Which of this project's sending domains the breakdown may cover, and what to say about them."""

    # Domains whose metrics the caller may read.
    readable: tuple[str, ...]
    # Domains hidden because a project behind them is one the caller cannot open.
    withheld: tuple[str, ...]
    # Readable domains another project also sends from, so their counts include its email.
    shared: tuple[str, ...]


def _isp_domains(team: Team, user_id: int) -> IspDomains:
    """
    Resolve this project's verified sending domains against who else sends from them.

    VDM keys its metrics on the domain, so a domain a second project also sends from returns both
    projects' email. Reading that needs access to every project behind the domain: without it the
    breakdown would hand a member the daily volume of a project they cannot open. A domain that
    survives that check but is still shared gets said so, because its counts describe more email
    than this project sent.
    """
    domains = verified_email_domains(team_id=team.id)
    if not domains:
        return IspDomains(readable=(), withheld=(), shared=())

    sharers = email_domain_sharers(team_id=team.id, domains=domains)

    if not any(sharers.values()):
        return IspDomains(readable=tuple(domains), withheld=(), shared=())

    # A sharer outside this organization is never visible, so a cross-organization domain fails
    # closed through the same subset test rather than needing a branch of its own. Not dead code:
    # the guard in EmailIntegration.create_native_integration matches config__domain exactly, so a
    # subdomain of a domain another organization verified is not blocked from being added.
    projects = authorization.list_objects(
        resource=Resource(type=ResourceType.PROJECT, organization_id=team.organization_id),
        action=Action.VIEW,
        subject=Subject(user_id=user_id),
    )
    visible = {int(project_id) for project_id in projects.ids} if projects.complete and not projects.excluded else set()
    # Partitioned in one pass so the two lists stay complements. Set comparison is a partial order,
    # not a total one, so a domain whose sharers are neither a subset nor a superset of the visible
    # teams would fall through a pair of independent tests and be reported as neither.
    readable: list[str] = []
    withheld: list[str] = []
    for domain in domains:
        (readable if sharers[domain] <= visible else withheld).append(domain)
    return IspDomains(
        readable=tuple(readable),
        withheld=tuple(withheld),
        shared=tuple(domain for domain in readable if sharers[domain]),
    )


class EmailSendingRatesSerializer(serializers.Serializer):
    """Bounce/complaint rates over the last 30 days of workflow email, computed on the fly from app metrics."""

    bounce_rate = serializers.FloatField(
        read_only=True,
        help_text=(
            "Hard (permanent) bounces / emails sent over the last 30 days (0-1), matching how AWS "
            "counts its bounce rate — transient bounces (greylisting, mailbox full) are excluded. "
            "Bounces are counted when the feedback arrives, so the ratio is approximate at the "
            "window boundary and capped at 1."
        ),
    )
    complaint_rate = serializers.FloatField(
        read_only=True,
        help_text=(
            "Spam complaints / emails sent over the last 30 days (0-1). Complaints are counted "
            "when the feedback arrives, so the ratio is approximate at the window boundary and "
            "capped at 1."
        ),
    )
    emails_sent = serializers.IntegerField(read_only=True, help_text="Emails sent in the last 30 days.")


class WorkflowEmailSendingRatesSerializer(EmailSendingRatesSerializer):
    hog_flow_id = serializers.UUIDField(read_only=True, help_text="The workflow these rates are for.")
    hog_flow_name = serializers.CharField(
        read_only=True, allow_blank=True, help_text="Display name of the workflow; empty for unnamed workflows."
    )
    email_sending_paused = serializers.BooleanField(
        read_only=True,
        help_text=(
            "True when PostHog paused this workflow's email automatically because its complaint or "
            "hard bounce rate crossed a threshold. Independent of the AWS tenant verdict and of the "
            "project-wide suspension."
        ),
    )
    email_sending_paused_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the pause started; null when not paused."
    )
    email_sending_paused_reason = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Plain-language reason for the pause, naming the signal and the window. Empty when not paused.",
    )


class AwsTenantFindingSerializer(serializers.Serializer):
    """An open reputation finding AWS SES raised for this project's email sending."""

    finding_type = serializers.ChoiceField(
        choices=["DKIM", "DMARC", "SPF", "BIMI", "COMPLAINT", "BOUNCE", "FEEDBACK_3P", "IP_LISTING"],
        read_only=True,
        help_text=(
            "What the finding is about: authentication setup (DKIM/DMARC/SPF/BIMI), recipient signals "
            "(COMPLAINT/BOUNCE/FEEDBACK_3P), or a blocklist listing (IP_LISTING)."
        ),
    )
    impact = serializers.ChoiceField(
        choices=["LOW", "HIGH"],
        read_only=True,
        help_text="AWS's impact rating. HIGH-impact findings can pause the project's sending automatically.",
    )
    description = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text=(
            "AWS's short description of the finding. Often a terse disambiguator (e.g. DKIM1) rather "
            "than full remediation prose — finding_type carries the remediation category."
        ),
    )
    last_updated_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When AWS last updated this finding."
    )


class AwsTenantReputationSerializer(serializers.Serializer):
    """Authoritative reputation for this project's SES tenant, as judged and enforced by AWS."""

    health = serializers.ChoiceField(
        choices=["healthy", "warning", "critical", "suspended"],
        read_only=True,
        help_text=(
            "Overall health derived from AWS's verdicts: healthy (no findings), warning (low-impact "
            "findings), critical (high-impact findings — sending may be paused), suspended (the SES "
            "tenant's sending is paused). Reflects AWS state only; PostHog-initiated suspensions are "
            "reported separately via email_sending_suspended."
        ),
    )
    sending_status = serializers.ChoiceField(
        choices=["ENABLED", "REINSTATED", "DISABLED"],
        read_only=True,
        help_text=(
            "The tenant's aggregate sending status. REINSTATED means sending was re-enabled after a "
            "pause and AWS is re-monitoring it."
        ),
    )
    findings = AwsTenantFindingSerializer(
        many=True, read_only=True, help_text="Open findings, if any, with AWS's remediation guidance."
    )


class IspSendingHealthSerializer(serializers.Serializer):
    """How one mailbox provider treated this project's email, from AWS SES's own delivery data."""

    isp = serializers.CharField(
        read_only=True,
        help_text="The recipient mailbox provider, as AWS names it — for example Gmail or Yahoo.",
    )
    emails_sent = serializers.IntegerField(read_only=True, help_text="Emails sent to this provider during the window.")
    delivery_rate = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Emails this provider accepted, divided by emails sent to it (0-1). Acceptance is not "
            "inbox placement: a provider can accept a message and still file it as spam. Null when "
            "the underlying metric could not be loaded from AWS, which is not the same as zero."
        ),
    )
    bounce_rate = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Hard (permanent) bounces at this provider, divided by emails sent to it (0-1). Null "
            "when the underlying metric could not be loaded from AWS."
        ),
    )
    transient_bounce_rate = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Soft (transient) bounces at this provider, divided by emails sent to it (0-1). These "
            "are deferrals the provider may accept on a retry, such as a full mailbox, greylisting "
            "or rate limiting, so they are counted apart from permanent bounces. Null when the "
            "underlying metric could not be loaded from AWS."
        ),
    )
    complaint_rate = serializers.FloatField(
        read_only=True,
        allow_null=True,
        help_text=(
            "Spam complaints from this provider, divided by the deliveries it reports complaints "
            "for (0-1). Null when there is no rate to state — the provider runs no feedback loop, "
            "or nothing was delivered — and also when the metric could not be loaded from AWS."
        ),
    )
    complaint_base = serializers.IntegerField(
        read_only=True,
        help_text=(
            "Deliveries the provider reports complaints for, which is what `complaint_rate` "
            "divides by. Far smaller than `emails_sent`, so a caller deciding whether the rate "
            "rests on enough volume has to weigh it against this. Zero when there is no base."
        ),
    )
    unavailable = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text=(
            "Rates AWS did not return for this provider, from `delivery`, `bounce`, "
            "`transient_bounce` and `complaint`. "
            "A rate named here is missing, not zero, and the UI says so rather than showing a number."
        ),
    )


class EmailSendingNextTierSerializer(serializers.Serializer):
    """What the project needs to do for the daily tier check to raise its allowance one step."""

    emails_per_day = serializers.IntegerField(read_only=True, help_text="How many emails the next tier allows per day.")
    daily_target = serializers.IntegerField(
        read_only=True, help_text="Emails the project must send in a day for that day to count toward the next tier."
    )
    days_required = serializers.IntegerField(
        read_only=True, help_text="Separate days the project must reach daily_target on."
    )
    days_reached = serializers.IntegerField(
        read_only=True,
        help_text="Days since the last tier change the project reached daily_target on, up to days_required.",
    )
    not_before = serializers.DateTimeField(
        read_only=True,
        help_text="The earliest time the next tier can be granted, counted from the last tier change or, before any change, from project creation.",
    )


class EmailSendingRecentRatesSerializer(serializers.Serializer):
    """Rates over the short window the daily tier check demotes on, with the limits it applies."""

    window_days = serializers.IntegerField(read_only=True, help_text="Days the rates cover.")
    emails_sent = serializers.IntegerField(read_only=True, help_text="Workflow emails sent in the window.")
    bounce_rate = serializers.FloatField(read_only=True, help_text="Hard bounces divided by emails sent, from 0 to 1.")
    complaint_rate = serializers.FloatField(
        read_only=True, help_text="Spam complaints divided by emails sent, from 0 to 1."
    )
    complaints = serializers.IntegerField(
        read_only=True,
        help_text="Spam complaints received in the window, including complaints about emails sent before it.",
    )
    max_bounce_rate = serializers.FloatField(read_only=True, help_text="Bounce rate above which the allowance drops.")
    max_complaint_rate = serializers.FloatField(
        read_only=True, help_text="Spam complaint rate above which the allowance drops."
    )
    bounces_within_limits = serializers.BooleanField(
        read_only=True,
        help_text="False when the daily check would lower the allowance because of bounces. A window with too few "
        "emails to judge counts as within limits.",
    )
    complaints_within_limits = serializers.BooleanField(
        read_only=True,
        help_text="False when the daily check would lower the allowance because of spam complaints. A window with too "
        "few emails and complaints to judge counts as within limits.",
    )


EMAIL_SENDING_ALLOWANCE_CHANGE_REASONS = [
    "clean_and_used",
    "trusted_account",
    "inactive",
    "rates_above_threshold",
    "workflow_auto_paused",
    "ses_reputation_high",
    "ses_tenant_paused",
    "staff_suspension",
    "staff_set",
]


class EmailSendingAllowanceChangeSerializer(serializers.Serializer):
    changed_at = serializers.DateTimeField(read_only=True, help_text="When the allowance changed.")
    previous_emails_per_day = serializers.IntegerField(
        read_only=True, help_text="Emails allowed per day before the change."
    )
    emails_per_day = serializers.IntegerField(read_only=True, help_text="Emails allowed per day after the change.")
    reason = serializers.CharField(
        read_only=True,
        help_text="Why the allowance changed. One of: " + ", ".join(EMAIL_SENDING_ALLOWANCE_CHANGE_REASONS) + ".",
    )


class EmailSendingAllowanceSerializer(serializers.Serializer):
    """How much workflow email this project may send, and how much of that it has used."""

    tier = serializers.IntegerField(
        read_only=True,
        help_text="The project's current sending tier. Projects start at 0 and move up as they build a clean sending history.",
    )
    max_tier = serializers.IntegerField(
        read_only=True, help_text="The highest tier there is, so the current tier can be shown as progress."
    )
    emails_per_day = serializers.IntegerField(read_only=True, help_text="How many emails this tier allows per day.")
    max_batch_audience = serializers.IntegerField(
        read_only=True, help_text="The largest audience this tier allows for a single batch send."
    )
    emails_sent_last_day = serializers.IntegerField(
        read_only=True, help_text="Emails sent by this project's workflows in the last 24 hours."
    )
    enforced = serializers.BooleanField(
        read_only=True,
        help_text="True when these allowances are applied to sends. False while they are only being measured.",
    )
    rate_limited_max_batch_audience = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="The largest audience a single email batch may reach when its sending rate limit is slow enough. "
        "Null when no rate limit raises max_batch_audience.",
    )
    next_tier = EmailSendingNextTierSerializer(
        read_only=True,
        allow_null=True,
        help_text="How to reach the next tier. Null at the top tier or when PostHog set the tier by hand.",
    )
    recent_rates = EmailSendingRecentRatesSerializer(
        read_only=True,
        allow_null=True,
        help_text="The rates the daily tier check demotes on. Null when PostHog set the tier by hand.",
    )
    recent_changes = EmailSendingAllowanceChangeSerializer(
        many=True, read_only=True, help_text="Allowance changes from the last 90 days, newest first, at most 5."
    )


class EmailInfrastructureHealthSerializer(serializers.Serializer):
    """How email from every project in this PostHog region fared, from AWS SES's own delivery data."""

    emails_sent_at_least = serializers.IntegerField(
        read_only=True,
        help_text=(
            "A lower bound on the emails sent during the window, rounded down to one significant figure "
            "(1,234,567 sent reads as 1,000,000). The exact count is not exposed."
        ),
    )
    bounce_rate = serializers.FloatField(
        read_only=True,
        help_text="Hard (permanent) bounces divided by emails sent (0-1), rounded up to 0.0001.",
    )
    complaint_rate = serializers.FloatField(
        read_only=True,
        help_text=(
            "Spam complaints divided by deliveries to mailbox providers that report complaints (0-1), "
            "rounded up to 0.0001."
        ),
    )


class TeamEmailReputationResponseSerializer(serializers.Serializer):
    aws = AwsTenantReputationSerializer(
        allow_null=True,
        read_only=True,
        help_text=(
            "Sending health as judged and enforced by AWS SES for this project's tenant; null when "
            "the caller lacks project-wide workflow access, no tenant is provisioned, or AWS is "
            "unreachable."
        ),
    )
    reputation = EmailSendingRatesSerializer(
        allow_null=True,
        read_only=True,
        help_text=(
            "Project-wide rates across all workflow email in the last 30 days (including sends from "
            "since-deleted workflows); null when nothing was sent."
        ),
    )
    workflows = WorkflowEmailSendingRatesSerializer(
        many=True,
        read_only=True,
        help_text="Rates per workflow, worst first (complaint rate, then bounce rate), capped at the worst 50.",
    )
    isps = IspSendingHealthSerializer(
        many=True,
        read_only=True,
        help_text=(
            "Sending health per mailbox provider, busiest first. Empty when the caller lacks "
            "project-wide workflow access, no sending domain is verified, or AWS has no data yet."
        ),
    )
    isp_shared_domains = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text=(
            "Sending domains behind the breakdown that another project also sends from, so its "
            "counts include that project's email. Empty when every domain is this project's alone."
        ),
    )
    isp_withheld_domains = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text=(
            "Sending domains left out of the breakdown because another project sends from them and "
            "the caller cannot access that project. Empty when nothing is withheld."
        ),
    )
    email_sending_suspended = serializers.BooleanField(
        read_only=True,
        help_text="True while workflow email sending is suspended for this project to protect deliverability.",
    )
    email_sending_suspended_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When email sending was suspended; null while sending is enabled.",
    )
    email_sending_suspension_reason = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Staff-authored reason shown to customers alongside the suspension notice; empty when not suspended.",
    )
    sending_allowance = EmailSendingAllowanceSerializer(
        allow_null=True,
        read_only=True,
        help_text=(
            "The project's sending tier, what it allows, and how much of it has been used; null when the "
            "caller lacks project-wide workflow access. Tiers grow on their own as the project builds a clean "
            "sending record."
        ),
    )
    infrastructure = EmailInfrastructureHealthSerializer(
        allow_null=True,
        read_only=True,
        help_text=(
            "Sending health across every project in this PostHog region over the last 30 whole days, which "
            "all send through the same infrastructure. Null when AWS is unreachable or has no data, when "
            "the region sent too few emails for its totals to stay private, or while the feature is not "
            "yet released to this project."
        ),
    )


class EmailSendingSuspensionStatusSerializer(serializers.Serializer):
    """Cheap suspension-only read for the persistent scene-wide banner — no reputation computation."""

    email_sending_suspended = serializers.BooleanField(
        read_only=True,
        help_text="True while workflow email sending is suspended for this project to protect deliverability.",
    )
    email_sending_suspended_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="When email sending was suspended; null while sending is enabled.",
    )
    email_sending_suspension_reason = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Staff-authored reason shown to customers alongside the suspension notice; empty when not suspended.",
    )


class WorkflowEmailPauseStatusSerializer(serializers.Serializer):
    """Whether PostHog paused this one workflow's email sending, and why."""

    email_sending_paused = serializers.BooleanField(
        read_only=True,
        help_text=(
            "True while this workflow's email is paused because its spam complaint or hard bounce rate "
            "crossed a threshold."
        ),
    )
    email_sending_paused_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the pause started; null when not paused."
    )
    email_sending_paused_reason = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Plain-language reason for the pause, naming the signal and the window. Empty when not paused.",
    )
    email_sending_resumed_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When sending was last resumed. Detector windows start after this, so resuming does not "
            "immediately re-trip on older feedback. Null if never paused."
        ),
    )


class BroadcastConversionCandidateSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Workflow id.")
    name = serializers.CharField(read_only=True, allow_blank=True, help_text="Workflow name. Empty when unnamed.")
    status = serializers.ChoiceField(choices=HogFlowState.choices, read_only=True, help_text="Workflow status.")


class BroadcastConversionCandidatesSerializer(serializers.Serializer):
    """Workflows that only send one email to a batch audience and can move to broadcasts."""

    has_more = serializers.BooleanField(
        read_only=True, help_text="True when more workflows can move than `results` lists."
    )
    results = BroadcastConversionCandidateSerializer(
        many=True,
        read_only=True,
        help_text=f"The most recently updated candidates, at most {BROADCAST_CONVERSION_CANDIDATE_LIMIT}.",
    )


class HogFlowConvertedToBroadcastSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="Id of the workflow that is now a broadcast.")
    origin_product = serializers.ChoiceField(
        choices=HogFlowOriginProduct.choices,
        read_only=True,
        help_text="The product that now owns the workflow. Always `broadcasts`.",
    )


class HogFlowLastRunSerializer(serializers.Serializer):
    task_id = serializers.UUIDField(read_only=True, help_text="The task this run belongs to.")
    status = serializers.CharField(
        read_only=True,
        help_text="Status of the task's newest run: not_started, queued, in_progress, completed, failed or cancelled.",
    )
    ran_at = serializers.DateTimeField(
        read_only=True, help_text="When the run started, or when the task was created if it has no run yet."
    )


class HogFlowWarningSerializer(serializers.Serializer):
    code = serializers.ChoiceField(
        choices=HogFlowWarningCode.choices,
        read_only=True,
        help_text=(
            "test_sender_live: the workflow is enabled and at least one email step sends from the PostHog "
            "test sender. Those steps reach only verified members of the organization."
        ),
    )
    message = serializers.CharField(read_only=True, help_text="What to tell the user, with the link that fixes it.")


def _live_test_sender_steps(hog_flow: Workflow) -> list[dict]:
    if hog_flow.status != HogFlowState.ACTIVE or not isinstance(hog_flow.actions, list):
        return []
    return [
        action
        for action in hog_flow.actions
        if isinstance(action, dict) and action.get("type") == SANDBOX_EMAIL_ACTION_TYPE
    ]


def _test_sender_live_warning(team_id: int, steps: list[dict]) -> dict[str, str]:
    setup_url = absolute_uri(f"/project/{team_id}/workflows/channels/email/new")
    return {
        "code": HogFlowWarningCode.TEST_SENDER_LIVE,
        "message": (
            "This live workflow has email steps on the PostHog test sender. They reach only verified members "
            f"of your organization, and everyone else is skipped. To reach your users, {_test_sender_next_step(steps)}. "
            f"If you don't have a verified sender yet, set up your sending domain: {setup_url}"
        ),
    }


def _test_sender_next_step(steps: list[dict]) -> str:
    # The sender switch refuses a step written in Hog, so those steps need a replacement instead.
    hog_steps = sum(1 for step in steps if not written_in_liquid(step))
    if hog_steps == 0:
        return "switch those steps to a verified sender"
    if hog_steps == len(steps):
        return "replace each one with a new Liquid email step on a verified sender, as a step written in Hog can't switch senders"
    return (
        "switch the steps written in Liquid to a verified sender, and replace each step written in Hog "
        "with a new Liquid email step on that sender"
    )


# Each tag costs get_or_create round trips in set_tags_on_object, so cap the list.
_MAX_WORKFLOW_TAGS = 10


class HogFlowMinimalSerializer(UserAccessControlSerializerMixin, serializers.Serializer):
    # The fields the model used to supply. Each is read-only here; the full serializer declares the
    # writable ones again, so those are typed as any field.
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True, allow_null=True)
    description = serializers.CharField(read_only=True)
    version = serializers.IntegerField(read_only=True)
    status = serializers.ChoiceField(choices=HogFlowState.choices, read_only=True)
    origin_product = serializers.ChoiceField(choices=HogFlowOriginProduct.choices, read_only=True, allow_null=True)
    kind = serializers.SerializerMethodField(
        help_text=(
            "What the workflow is: the surface that owns it (loop, broadcast, transactional email or push), "
            "else messaging when a live step sends email, SMS or push, else automation."
        )
    )
    channels = serializers.SerializerMethodField(
        help_text="Channels the live steps send on: email, sms or push. Empty when no step sends a message."
    )
    created_at = serializers.DateTimeField(read_only=True)
    created_by = UserBasicSerializer(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    trigger = serializers.JSONField(read_only=True)
    trigger_masking: serializers.Field = serializers.JSONField(read_only=True, allow_null=True)
    conversion: serializers.Field = serializers.JSONField(read_only=True, allow_null=True)
    exit_condition = serializers.ChoiceField(choices=HogFlowExitCondition.choices, read_only=True)
    email_sending_rate_limit: serializers.Field = serializers.JSONField(read_only=True, allow_null=True)
    edges: serializers.Field = serializers.JSONField(read_only=True)
    actions: serializers.Field = serializers.JSONField(read_only=True)
    abort_action = serializers.CharField(read_only=True, allow_null=True)
    variables: serializers.Field = serializers.JSONField(read_only=True, allow_null=True)
    billable_action_types = serializers.JSONField(read_only=True, allow_null=True)
    last_run = serializers.SerializerMethodField(
        help_text="Newest task this loop workflow created, as its last run. Null when the workflow is not a loop or has not run."
    )
    draft = serializers.JSONField(
        read_only=True,
        help_text=(
            "Staged content changes awaiting publish — a full snapshot of the workflow's actions, edges and "
            "settings. Null when there's nothing staged. Test it with a use_draft test run, then promote it "
            "with the publish endpoint or throw it away with discard_draft."
        ),
    )
    pending_suggestions = serializers.SerializerMethodField(
        help_text="How many suggested changes are waiting for a person on this workflow. Counted on the list only."
    )
    suggestions_enabled = serializers.SerializerMethodField(
        help_text="Whether someone turned suggestions on for this workflow. Read on the list only."
    )
    tags = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text="Tags for organizing workflows, for example by team or use case. Sorted by name.",
    )
    warnings = serializers.SerializerMethodField(
        help_text=(
            "Problems with how the live workflow sends that the user must hear about. Empty when there are none. "
            "Relay each message to the user."
        )
    )

    class Meta:
        # The fields each serializer returns, in this order. get_fields applies it.
        fields = [
            "id",
            "name",
            "description",
            "tags",
            "version",
            "status",
            "origin_product",
            "kind",
            "channels",
            "created_at",
            "created_by",
            "updated_at",
            "trigger",
            "trigger_masking",
            "conversion",
            "exit_condition",
            "email_sending_rate_limit",
            "edges",
            "actions",
            # Search matches pending draft content too, so the list carries the draft for the row to
            # show which staged step matched.
            "draft",
            "abort_action",
            "variables",
            "billable_action_types",
            "user_access_level",
            "last_run",
            "pending_suggestions",
            "suggestions_enabled",
            "tags",
            "warnings",
        ]
        read_only_fields = fields

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        return {name: fields[name] for name in self.Meta.fields}

    @extend_schema_field(HogFlowLastRunSerializer(allow_null=True))
    def get_last_run(self, instance: Workflow) -> dict | None:
        if instance.origin_product != HogFlowOriginProduct.LOOPS:
            return None
        # The list view batches this lookup for the whole page; other responses carry one flow.
        last_runs: dict[uuid_mod.UUID, WorkflowLastRunDTO] | None = self.context.get("workflow_last_runs")
        if last_runs is None:
            request = self.context.get("request")
            user_id = request.user.id if request is not None else None
            last_runs = list_workflow_last_runs(instance.team_id, user_id, [instance.id])
        last_run = last_runs.get(instance.id)
        return HogFlowLastRunSerializer(last_run).data if last_run else None

    @extend_schema_field(serializers.ChoiceField(choices=WorkflowKind.choices))
    def get_kind(self, instance: Workflow) -> str:
        return kind_of(instance.origin_product, channels_of(instance.actions)).value

    @extend_schema_field(serializers.ListField(child=serializers.ChoiceField(choices=MessageChannel.choices)))
    def get_channels(self, instance: Workflow) -> list[str]:
        return sorted(channel.value for channel in channels_of(instance.actions))

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_pending_suggestions(self, hog_flow: Workflow) -> int | None:
        # Annotated on the list queryset only; the detail serializer leaves it out.
        return getattr(hog_flow, "pending_suggestions", None)

    @extend_schema_field(serializers.BooleanField(allow_null=True))
    def get_suggestions_enabled(self, hog_flow: Workflow) -> bool | None:
        # A workflow with suggestions on but none waiting is still worth telling apart in the list.
        return getattr(hog_flow, "suggestions_enabled", None)

    @extend_schema_field(HogFlowWarningSerializer(many=True))
    def get_warnings(self, hog_flow: Workflow) -> list[dict[str, str]]:
        steps = _live_test_sender_steps(hog_flow)
        return [_test_sender_live_warning(hog_flow.team_id, steps)] if steps else []

    def validate(self, attrs: dict) -> dict:
        if isinstance(self.instance, WorkflowEditState):
            # The access-control mixin reads field-level rules off a model class. The workflow model
            # declares none, so there is nothing to check for an edit state.
            return attrs
        return super().validate(attrs)

    def get_user_access_level(self, obj: Any) -> Optional[str]:
        if isinstance(obj, Workflow):
            # The service resolved the level when it built the contract.
            return obj.user_access_level
        return super().get_user_access_level(obj)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if isinstance(instance, Workflow):
            # The service masked the secret inputs when it built the contract.
            return data
        # Never return secret function inputs. Replace each set secret with the {"secret": True}
        # presence marker in the live actions, the trigger and, when present, the staged draft's
        # actions. Values come from the encrypted columns (or legacy plaintext).
        # The template cache lives on the context so a list render dedupes lookups across flows.
        mask_workflow_fields(
            data,
            live_actions=None,
            live_trigger=None,
            encrypted_inputs=None,
            draft_encrypted_inputs=None,
            template_cache=self.context.setdefault("_hogflow_template_cache", {}),
            mask_trigger=False,
        )
        return data


class HogFlowSummarySerializer(HogFlowMinimalSerializer):
    # Metadata-only listing view. Deliberately omits the action graph (actions/edges) and other
    # detail-only fields: an action's `config` can hold credential-like values (e.g. a webhook
    # Authorization header), and a workflow *listing* must not broaden their visibility. Full
    # definitions stay behind retrieve. Used for MCP list requests; see get_serializer_class.
    class Meta(HogFlowMinimalSerializer.Meta):
        fields = [
            "id",
            "name",
            "description",
            "tags",
            "version",
            "status",
            "origin_product",
            "created_at",
            "created_by",
            "updated_at",
            "trigger",
            "user_access_level",
            "warnings",
        ]
        read_only_fields = fields


def _refuse_launch_without_experiment_access(context: dict[str, Any], team: Team, actions: list[dict]) -> None:
    # Publishing an A/B test creates and launches an experiment, so the caller needs the access Experiments asks for.
    if not any(
        action.get("type") == AB_TEST_ACTION_TYPE and "experiment_id" not in (action.get("config") or {})
        for action in actions
    ):
        return
    request = context.get("request")
    # Canvas enables a workflow with no request, so it can't show the caller's key may start experiments.
    if request is None:
        raise serializers.ValidationError(
            {"actions": "Publish this workflow from the editor or the API to start its A/B test."}
        )
    scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    if scopes is not None and "*" not in scopes and scopes_not_covered(scopes, ["experiment:write"]):
        raise serializers.ValidationError(
            {"actions": "Publishing an A/B test needs a key with the experiment:write scope."}
        )
    user = request.user
    user_id = user.pk if user is not None and user.is_authenticated else None
    if user_id is None or isinstance(user, SyntheticUser):
        return
    if not authorization.check(
        resource=Resource(type=ResourceType.EXPERIMENT, project_id=team.pk),
        action=Action.EDIT,
        subject=Subject(user_id=user_id),
    ):
        raise serializers.ValidationError(
            {"actions": "Publishing an A/B test starts an experiment. Ask for edit access to experiments."}
        )


def _refuse_copy_without_experiment_access(
    context: dict[str, Any], team: Team, experiment_id: int, created_by_id: int | None
) -> None:
    # A copy reads the test's metric and filters from its experiment, so the caller needs to see that experiment.
    request = context.get("request")
    scopes = get_authenticator_scopes(getattr(request, "successful_authenticator", None))
    if scopes is not None and "*" not in scopes and scopes_not_covered(scopes, ["experiment:read"]):
        raise serializers.ValidationError(
            {"config": {"experiment_id": "Copying an A/B test needs a key with the experiment:read scope."}}
        )
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or isinstance(user, SyntheticUser):
        return
    # Experiments live on the project's main team, so its access rules apply in every environment.
    if not authorization.check(
        resource=Resource(
            type=ResourceType.EXPERIMENT, id=str(experiment_id), project_id=team.project_id, created_by_id=created_by_id
        ),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    ):
        # The same answer as a missing experiment, so a copy can't tell which ids exist.
        raise serializers.ValidationError({"config": {"experiment_id": "This project has no such experiment."}})


class HogFlowSerializer(HogFlowMinimalSerializer):
    origin_product = serializers.ChoiceField(
        choices=HogFlowOriginProduct.choices,
        required=False,
        allow_null=True,
        help_text="Product surface that owns this workflow (e.g. `loops` for Desktop loops). Set only when "
        "creating a workflow, and never to `transactional_email_keys`: the email send API sets that one. "
        "Filter the list with `?origin_product=`.",
    )
    source_record = serializers.RegexField(
        r"^[a-z_]+:[A-Za-z0-9_-]+$",
        max_length=255,
        required=False,
        allow_null=True,
        write_only=True,
        help_text="The record another product's entry point started this workflow from, as '<kind>:<id>'. "
        "Set only when creating a workflow. Filter the list with `?source_record=`.",
    )
    entry_attempt_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        write_only=True,
        help_text="The call-to-action impression this workflow started from. Set only when creating a workflow.",
    )
    name = serializers.CharField(
        max_length=400, required=False, allow_null=True, allow_blank=True, help_text="Workflow name."
    )
    description = serializers.CharField(required=False, allow_blank=True, default="", help_text="Optional description.")
    tags = serializers.ListField(
        child=serializers.CharField(max_length=255),  # Tag.name column limit.
        required=False,
        max_length=_MAX_WORKFLOW_TAGS,
        help_text=(
            "Tags for organizing workflows, for example by team or use case. Tags are shared with the rest of "
            "the project. Omit to keep the current tags, send an empty list to remove them all."
        ),
    )
    status = serializers.ChoiceField(
        choices=HogFlowState.choices,
        required=False,
        help_text="draft (no execution), active (live), archived (disabled).",
    )
    trigger_masking = HogFlowMaskingSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Optional dedup/throttle on an already-matched trigger: {hash: <HogQL template>, "
            "ttl: <seconds, 60-94608000>, threshold?: <int>}. Without threshold: fire once per hash, then "
            "suppress repeats within ttl (hash '{person.id}' = once per person per ttl). With threshold N: fire "
            "once per N matches of the same hash — a sampler, the 1st then every Nth. Throttles an "
            "already-qualifying trigger; it doesn't decide who enters. Server compiles bytecode from hash; "
            "omit to disable."
        ),
    )
    conversion = HogFlowConversionSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Conversion goal. filters: ARRAY of property conditions [{key, value, operator, type: event|person|group}]; "
            "events: event-based goals [{filters: {events: [...]}}]; "
            "window: how long after entry a conversion counts, as a duration string such as '7d' or '12h', "
            "maximum '365d'. "
            "Required for exit_on_conversion / exit_on_trigger_not_matched_or_conversion. "
            "bytecode compiled server-side."
        ),
    )
    exit_condition = serializers.ChoiceField(
        choices=HogFlowExitCondition.choices,
        required=False,
        help_text=(
            "exit_only_at_end: only at exit node (default). "
            "exit_on_conversion: also on conversion (needs 'conversion'; silent no-op otherwise). "
            "exit_on_trigger_not_matched: also when trigger filter stops matching. "
            "exit_on_trigger_not_matched_or_conversion: both (needs 'conversion'). "
            "Only event and cohort triggers are re-checked, so on any other trigger these two are stored as "
            "exit_only_at_end and exit_on_conversion. A cohort trigger no longer matches once the person "
            "leaves the cohort (or rejoins it, for a 'left' trigger)."
        ),
    )
    email_sending_rate_limit = HogFlowEmailSendingRateLimitSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Optional email pacing for deliverability: {count, period: 'minute' | 'hour'}. The email worker "
            "spreads this workflow's sends to stay under the limit; over-limit sends wait for capacity instead "
            "of failing. Null disables pacing."
        ),
    )
    edges = serializers.ListField(
        child=HogFlowEdgeSerializer(),
        required=False,
        help_text=(
            "Graph edges: [{from, to, type: 'continue'|'branch', index?}]. 'continue' = fall-through "
            "(sequential, or no-match path of conditional_branch). 'branch' requires 'index': matches "
            "config.conditions[index] on conditional_branch / wait_until_condition. Every non-exit action "
            "needs a reachable next action ('No next action found' otherwise)."
        ),
    )
    actions = serializers.ListField(
        child=HogFlowActionSerializer(),
        required=True,
        help_text="Ordered action nodes. Exactly one type='trigger' required. Typically one type='exit' too.",
    )
    variables = HogFlowVariableSerializer(required=False, help_text="Workflow vars (key, type, default). Total <5KB.")
    schedules = HogFlowScheduleSerializer(
        many=True,
        read_only=True,
        help_text=(
            "Recurring schedules attached to this workflow (read-only here; manage via the schedules sub-resource). "
            "A batch/schedule workflow only fires when it's active AND has an active schedule. Empty for "
            "non-scheduled workflows."
        ),
    )

    draft_updated_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When the draft was last written; null when there's no staged draft. Pass this to publish (and as "
            "base_updated_at on further draft edits) so a concurrent editor's changes aren't clobbered — a "
            "mismatch returns 409."
        ),
    )
    action_redirects = serializers.DictField(
        child=serializers.CharField(),
        read_only=True,
        allow_null=True,
        help_text=(
            "Skip-forward map for deleted steps: {deleted_action_id: next surviving action_id}. Maintained "
            "automatically when a live graph edit deletes actions, so in-flight runs parked on a deleted step "
            "continue at its surviving successor instead of exiting. Null when no live deletions have occurred."
        ),
    )
    email_sending_paused_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When PostHog paused this workflow's email automatically because its spam complaint or hard "
            "bounce rate crossed a threshold. Null when sending is not paused. Read-only: only the "
            "resume_email_sending endpoint clears a pause, so a normal update or publish can't lift it."
        ),
    )
    email_sending_paused_reason = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text="Plain-language reason for the pause, naming the signal and the window. Empty when not paused.",
    )
    email_sending_paused_by = serializers.CharField(
        read_only=True,
        allow_blank=True,
        help_text=(
            'Who paused it: "auto" for the deliverability detector, "staff" for PostHog staff. A staff '
            "pause can only be resumed by staff, so the resume endpoint refuses it. Empty when not paused."
        ),
    )
    email_sending_pause_requires_support = serializers.SerializerMethodField(
        help_text=(
            "True when only PostHog staff can lift the current pause: staff placed it, or it landed "
            "shortly after a resume, so another self-serve resume is not offered. False when not "
            "paused or when the resume endpoint would accept the caller."
        ),
    )

    @extend_schema_field(serializers.BooleanField())
    def get_email_sending_pause_requires_support(self, hog_flow: Workflow) -> bool:
        return pause_requires_staff(
            paused_at=hog_flow.email_sending_paused_at,
            paused_by=hog_flow.email_sending_paused_by,
            resumed_at=hog_flow.email_sending_resumed_at,
        )

    email_sending_resumed_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text=(
            "When sending was last resumed. Every detector window starts after this, so resuming does not "
            "immediately re-trip on the feedback that caused the pause. Null if never paused."
        ),
    )

    def _stages_draft(self) -> bool:
        # stage_draft rides the raw request body rather than being a serializer field, mirroring
        # base_updated_at (see perform_update, which does the actual draft routing off it).
        # Only perform_update honors the flag; every other action writes the live row whatever the body says.
        if getattr(self.context.get("view"), "action", None) not in ("update", "partial_update"):
            return False
        request = self.context.get("request")
        return bool(request is not None and getattr(request, "data", None) and request.data.get("stage_draft"))

    def to_internal_value(self, data):
        # When used as a nested field (the `configuration` override on test invocations) DRF never
        # binds `self.instance`, so fall back to the flow passed in via context so recovery still works.
        instance = cast(Optional[WorkflowEditState], self.instance) or self.context.get("instance")

        # Who a "Create AI task" step runs as: the existing creator for an update, or the
        # requesting user for a brand-new flow (matches the `created_by` a create() actually
        # writes). None outside a request (internal re-saves), where the skills check is skipped.
        owner = instance.created_by if instance else None
        if owner is None:
            request = self.context.get("request")
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                owner = user
        self.context["workflow_owner_id"] = owner.id if owner else None

        # Wait conditions the live flow already carries, so per-action validation can tell a newly
        # introduced clock condition from one we have been storing all along. Seeded here because
        # nested action validation runs during field processing, before validate() is reached.
        # Only an active flow's conditions count: a draft's actions come from lenient builder saves,
        # so exempting them would let enabling a draft skip the check.
        self.context["stored_wait_conditions"] = {
            action["id"]: (action.get("config") or {}).get("condition")
            for action in ((instance.actions if instance and instance.status == HogFlowState.ACTIVE else None) or [])
            if isinstance(action, dict) and action.get("id") and action.get("type") == "wait_until_condition"
        }

        self.context["stored_time_window_days"] = {
            action["id"]: (action.get("config") or {}).get("day")
            for action in ((instance.actions if instance and instance.status == HogFlowState.ACTIVE else None) or [])
            if isinstance(action, dict) and action.get("id") and action.get("type") == "wait_until_time_window"
        }

        # Durations the flow already stores, so the cap check refuses new over-cap values only.
        self.context["stored_durations"] = _stored_durations(instance)

        # delay_duration values a branch already carries, so the rejection below polices new writes
        # only. Unlike the flag-gated set this does not require an active flow: enabling a draft that
        # stores one is the case that would otherwise be refused, and the field is inert at runtime,
        # so there is no gate to bypass by smuggling it through a lenient draft save.
        self.context["stored_branch_delay_durations"] = {
            action["id"]: (action.get("config") or {}).get("delay_duration")
            for action in ((instance.actions if instance else None) or [])
            if isinstance(action, dict) and action.get("id") and action.get("type") == "conditional_branch"
        }

        # Action ids already stored with a flag-gated template, so the gate only polices new
        # adoption: a flow that was allowed to hold the step keeps validating after a flag
        # dial-down or eval blip (the gate fails closed), instead of becoming un-editable and
        # failing refresh_hog_flows. Only an active flow's steps count - active means the step
        # passed the gate at activation, whereas a draft can hold the step without ever passing
        # it (lenient web saves skip strict validation), so grandfathering a draft would let an
        # unflagged team activate the step.
        self.context["stored_gated_template_action_ids"] = {
            action["id"]
            for action in ((instance.actions if instance and instance.status == HogFlowState.ACTIVE else None) or [])
            if isinstance(action, dict)
            and action.get("id")
            and (action.get("config") or {}).get("template_id") in FLAG_GATED_TEMPLATE_IDS
        }

        self.context["stored_sandbox_action_ids"] = {
            action["id"]
            for action in [
                *((instance.actions if instance else None) or []),
                *(((instance.draft or {}).get("actions") if instance else None) or []),
            ]
            if isinstance(action, dict) and action.get("id") and action.get("type") == SANDBOX_EMAIL_ACTION_TYPE
        }

        self.context["stored_ab_test_configs"] = {
            action["id"]: action.get("config")
            for action in [
                *((instance.actions if instance else None) or []),
                *(((instance.draft or {}).get("actions") if instance else None) or []),
            ]
            if isinstance(action, dict) and action.get("id") and action.get("type") == AB_TEST_ACTION_TYPE
        }

        self.context["stored_static_cohort_ids"] = static_cohort_ids(instance.actions if instance else None)
        self.context["stored_opt_out_category_ids"] = opt_out_category_ids(instance.actions if instance else None)

        self.context["stored_batch_audience_filters"] = {
            action["id"]: (action.get("config") or {}).get("filters")
            for action in ((instance.actions if instance and instance.status == HogFlowState.ACTIVE else None) or [])
            if isinstance(action, dict)
            and action.get("id")
            and action.get("type") == "trigger"
            and (action.get("config") or {}).get("type") == "batch"
        }

        self.context["stored_cohort_triggers"] = {
            action["id"]: {
                "cohort_id": (action.get("config") or {}).get("cohort_id"),
                "transition": (action.get("config") or {}).get("transition"),
            }
            for action in ((instance.actions if instance and instance.status == HogFlow.State.ACTIVE else None) or [])
            if isinstance(action, dict)
            and action.get("id")
            and action.get("type") == "trigger"
            and (action.get("config") or {}).get("type") == "cohort"
        }

        # Realtime cohorts an active flow's batch or schedule audience already sends to, so a flag
        # dial-down polices new adoption only, like stored_branch_conditions below.
        self.context["stored_realtime_audience_cohort_ids"] = {
            cohort_id
            for action in ((instance.actions if instance and instance.status == HogFlow.State.ACTIVE else None) or [])
            if isinstance(action, dict)
            and action.get("type") == "trigger"
            and (action.get("config") or {}).get("type") == "batch"
            for cohort_id in filter_cohort_ids((action.get("config") or {}).get("filters"))
        }

        self.context["stored_branch_conditions"] = {
            action["id"]: [
                _authored_condition(stored_condition)
                for stored_condition in [
                    *((action.get("config") or {}).get("conditions") or []),
                    (action.get("config") or {}).get("condition"),
                ]
                if isinstance(stored_condition, dict)
            ]
            for action in ((instance.actions if instance and instance.status == HogFlow.State.ACTIVE else None) or [])
            if isinstance(action, dict) and action.get("id") and action.get("type") == "conditional_branch"
        }

        # Grouped conditions stored in any status, not only active. Resuming a disabled workflow
        # revalidates its stored actions, and a Canvas resume has no request to evaluate the flag
        # against, so an active-only list would refuse a workflow that already holds groups.
        self.context["stored_grouped_branch_conditions"] = {
            action["id"]: [
                _authored_condition(stored_condition)
                for stored_condition in (action.get("config") or {}).get("conditions") or []
                if isinstance(stored_condition, dict)
                and isinstance(stored_condition.get("filters"), dict)
                and is_property_group(stored_condition["filters"].get("properties"))
            ]
            for action in ((instance.actions if instance else None) or [])
            if isinstance(action, dict) and action.get("id") and action.get("type") == "conditional_branch"
        }

        status = data.get("status")
        if status is None and instance:
            status = instance.status
        if status != "active":
            self.context["is_draft"] = True
        elif (
            instance is not None
            and instance.status == HogFlowState.ACTIVE
            and isinstance(data, dict)
            and bool(set(data.keys()) & set(DRAFT_CONTENT_FIELDS))
            and self._stages_draft()
        ):
            # A stage_draft content save writes the draft blob, not the live row (perform_update
            # routes it there), so it validates like any other draft: the web builder saves
            # incomplete steps mid-edit, and publish revalidates strictly before promoting
            # anything. _should_validate_strictly keeps programmatic callers strict regardless.
            self.context["is_draft"] = True

        # Existing decrypted secrets, keyed by action id, so child action validation can recover a
        # resent {"secret": true} marker. Includes legacy plaintext still inside the stored actions
        # (rows written before encryption shipped) as the base, then the encrypted live and draft
        # maps (draft wins) so an in-progress draft edit recovers the value the client actually saw.
        # Status-only activation revalidates live actions and must exclude draft values.
        # Must be set before super() runs, since the nested action serializers validate inside it.
        if instance is not None:
            # A server-side rewrite of the live actions sets live_secrets_only, so a staged credential
            # rotation stays in the draft until someone publishes it.
            status_only_activation = (
                status == HogFlowState.ACTIVE and instance.status != HogFlowState.ACTIVE and "actions" not in data
            )
            use_live_secrets = self.context.get("live_secrets_only") or status_only_activation
            secret_map = live_secret_map if use_live_secrets else existing_secret_map
            self.context["existing_encrypted_inputs"] = secret_map(
                instance, template_cache=self.context.setdefault("_hogflow_template_cache", {})
            )
            # Stored sender overrides, keyed by action id, so child action validation only holds
            # newly written custom sender addresses to the verified-domain rule. Draft wins over
            # live for the same reason as secrets: it is the value the client last saw.
            self.context["existing_action_email_from"] = _existing_email_from_by_action(instance)
            self.context["live_action_email_from"] = _existing_email_from_by_action(instance, include_draft=False)
            # Live "Run scout" notes, so only a new or changed note needs skill editor access.
            self.context["live_run_scout_notes"] = _live_run_scout_notes_by_action(instance)
            if (
                instance.status == HogFlowState.ACTIVE
                and getattr(self.context.get("view"), "action", None) != "publish"
            ):
                template_cache = self.context.setdefault("_hogflow_template_cache", {})
                schema_cache = self.context.setdefault("_liquid_template_schema_cache", {})
                live_state: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
                for action in instance.actions or []:
                    if not isinstance(action, dict) or not action.get("id"):
                        continue
                    config = action.get("config")
                    if not isinstance(config, dict):
                        continue
                    inputs = config.get("inputs")
                    if not isinstance(inputs, dict):
                        continue
                    action_type = action.get("type") or ""
                    if action_type == SANDBOX_EMAIL_ACTION_TYPE:
                        live_schema: list[dict[str, Any]] = [{"key": "email", "type": "native_email"}]
                    elif "function" in action_type or (
                        action_type == "trigger" and config.get("type") in ("webhook", "manual", "tracking_pixel")
                    ):
                        template_id = config.get("template_id") or STEP_TYPE_TEMPLATE_IDS.get(action_type) or ""
                        if template_id in template_cache:
                            cached = template_cache[template_id]
                            live_schema = list(cached.inputs_schema or []) if cached else []
                        else:
                            if template_id not in schema_cache:
                                schema_cache[template_id] = get_function_template_schema(template_id)
                            cached_schema = schema_cache[template_id]
                            live_schema = list(cached_schema.inputs_schema or []) if cached_schema else []
                    else:
                        continue
                    if not live_schema:
                        continue
                    live_state[action["id"]] = (inputs, live_schema)
                self.context["live_action_liquid_state"] = live_state

        # Warehouse-table triggers are row-scoped: step inputs may use the `{record.x}` alias for the
        # synced row. Flag it before child action validation so function-input compilation rewrites it.
        actions = data.get("actions")
        if actions is None and instance:
            actions = instance.actions
        self.context["is_dwh_source"] = any(
            isinstance(action, dict)
            and action.get("type") == "trigger"
            and (action.get("config") or {}).get("type") in DATA_WAREHOUSE_TRIGGER_TYPES
            for action in (actions or [])
        )
        return super().to_internal_value(_with_default_senders_on_new_email_steps(data, instance, self.context))

    class Meta:
        fields = [
            "id",
            "name",
            "description",
            "tags",
            "version",
            "status",
            "origin_product",
            "kind",
            "channels",
            "source_record",
            "entry_attempt_id",
            "created_at",
            "created_by",
            "updated_at",
            "trigger",
            "trigger_masking",
            "conversion",
            "exit_condition",
            "email_sending_rate_limit",
            "edges",
            "actions",
            "abort_action",
            "variables",
            "billable_action_types",
            "schedules",
            "user_access_level",
            "draft",
            "draft_updated_at",
            "action_redirects",
            "email_sending_paused_at",
            "email_sending_paused_reason",
            "email_sending_paused_by",
            "email_sending_pause_requires_support",
            "email_sending_resumed_at",
            "last_run",
            "tags",
            "warnings",
        ]
        read_only_fields = [
            "id",
            "version",
            "tags",
            "created_at",
            "created_by",
            "updated_at",
            "trigger",  # Derived from the trigger action in the actions array
            "abort_action",
            "billable_action_types",  # Computed field, not user-editable
            "schedules",  # Managed via the schedules sub-resource, surfaced read-only here
            "user_access_level",
            "draft",  # Written by draft routing (see perform_update / graph), never directly
            "draft_updated_at",
            "action_redirects",  # Computed from graph diffs at save time (see _refresh_action_redirects)
            # Set by the deliverability detector; only resume_email_sending clears a pause, so a
            # workflow update, publish or draft promotion can't be used to lift one.
            "email_sending_paused_at",
            "email_sending_paused_reason",
            "email_sending_paused_by",
            "email_sending_pause_requires_support",
            "email_sending_resumed_at",
            "last_run",
        ]

    def validate_origin_product(self, value: str | None) -> str | None:
        if value == HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS:
            raise serializers.ValidationError("A code send key's workflow is made by its first send.")
        return value

    def validate(self, data):
        instance = cast(Optional[WorkflowEditState], self.instance)
        is_draft = self.context.get("is_draft")

        # Reject duplicate action ids on any client-submitted actions array (create/update/graph), on
        # every path - not just the surgical /graph endpoint where validate_graph enforces it. Secret
        # recovery is keyed by action id, so a forged duplicate id could otherwise pull another action's
        # secret into an attacker-controlled step. Rejecting here blocks it before anything is written.
        submitted_actions = data.get("actions")
        if isinstance(submitted_actions, list):
            submitted_ids = [a.get("id") for a in submitted_actions if isinstance(a, dict)]
            duplicate_ids = sorted({aid for aid in submitted_ids if aid is not None and submitted_ids.count(aid) > 1})
            if duplicate_ids:
                raise serializers.ValidationError({"actions": f"Duplicate action id(s): {', '.join(duplicate_ids)}"})

        stored = instance or self.context.get("instance")
        actions = data.get("actions", instance.actions if instance else [])
        origin_product = stored.origin_product if stored else data.get("origin_product")
        if origin_product and any(
            isinstance(action, dict) and action.get("type") == SANDBOX_EMAIL_ACTION_TYPE
            for action in data.get("actions", stored.actions if stored else None) or []
        ):
            raise serializers.ValidationError(
                {
                    "actions": "Only workflows can use the PostHog test sender. Choose a verified email sender for this step."
                }
            )
        require_viewer_access_to_added_actions(
            self.context,
            {"actions": submitted_actions, "conversion": data.get("conversion")},
            {"actions": stored.actions, "conversion": stored.conversion} if stored else None,
        )
        if (
            instance is not None
            and "email_sending_rate_limit" in data
            and rate_limit_change_unpaces_batch(
                team_id=instance.team_id,
                hog_flow_id=instance.id,
                current=instance.email_sending_rate_limit,
                new=data["email_sending_rate_limit"],
            )
        ):
            raise serializers.ValidationError(
                {
                    "email_sending_rate_limit": (
                        "A broadcast sent at this rate limit is still sending. You can change the rate limit "
                        "once its sends finish."
                    )
                }
            )

        get_team = self.context.get("get_team")
        # The bulk apply writes the defaults it read once, so a newer team default must not mark them as custom edits.
        if isinstance(submitted_actions, list) and get_team is not None and not self.context.get("utm_defaults_apply"):
            # A test invocation passes the workflow through the context rather than as the instance.
            stored_actions = stored.actions if stored and isinstance(stored.actions, list) else []
            # A step saved only in the staged draft of an active workflow already exists too, so it is never seeded.
            draft_actions = (stored.draft or {}).get("actions") if stored else None
            existing_ids = [
                str(a["id"])
                for a in [*stored_actions, *(draft_actions if isinstance(draft_actions, list) else [])]
                if isinstance(a, dict) and a.get("id")
            ]
            utm_defaults = load_team_utm_defaults(get_team().id)
            seed_new_email_steps_with_utm_defaults(actions, existing_ids, utm_defaults)
            if stored:
                release_edited_email_utm_keys(
                    actions,
                    stored_actions,
                    stored.draft,
                    utm_defaults,
                    saving_draft=stored.status == HogFlowState.ACTIVE,
                )

        # A Replay Vision step can read its session from a variable, so changing variables alone changes what
        # it scans. Submitted actions get this check through HogFlowActionSerializer.
        if instance and "variables" in data and "actions" not in data:
            # A content edit on an active workflow can land in its staged draft, whose steps may differ.
            draft_actions = (instance.draft or {}).get("actions")
            for stored in (instance.actions, draft_actions):
                _require_replay_vision_editor_access(self.context.get("request"), self.context, stored)

        # When activating a draft, re-validate actions from the instance with full (non-draft) checks
        status = data.get("status", instance.status if instance else "draft")
        if status == "active" and instance and instance.status != "active" and "actions" not in data:
            action_serializer = HogFlowActionSerializer(
                data=instance.actions, many=True, context={**self.context, "instance": instance}
            )
            if not action_serializer.is_valid():
                # many=True yields a list of per-action errors despite the ReturnDict annotation
                action_errors = cast(list[Any], action_serializer.errors)
                raise serializers.ValidationError(
                    {"actions": _describe_action_errors(action_errors, cast(list[dict], instance.actions))}
                )
            actions = action_serializer.validated_data
            # Re-validation recovers stripped secret inputs back into these actions (mutating the
            # instance's in place). Route them through validated_data so the write re-strips them into
            # encrypted_inputs rather than persisting recovered secrets to the live actions blob.
            data["actions"] = actions

        if status == HogFlowState.ACTIVE and not is_draft and get_team is not None:
            live_flow = instance or self.context.get("instance")
            activating = live_flow is None or live_flow.status != HogFlowState.ACTIVE
            # Internal rewrites (UTM apply, refresh command) must not fail on a sender that broke after going live,
            # and an MCP edit that stages a draft gets this check when it's published.
            user_save = getattr(self.context.get("view"), "action", None) in WORKFLOW_SAVE_ACTIONS
            if activating or ("actions" in data and user_save and not self.context.get("stages_draft")):
                _refuse_unusable_email_senders(actions, team_id=get_team().id)
                _refuse_launch_without_experiment_access(self.context, get_team(), actions)
                _refuse_vague_ab_test_goals(self.context, get_team(), actions)

        # The trigger is derived from the actions. We can trust the action level validation and pull it out
        trigger_actions = [action for action in actions if action.get("type") == "trigger"]

        if len(trigger_actions) != 1:
            raise serializers.ValidationError({"actions": "Exactly one trigger action is required"})

        data["trigger"] = trigger_actions[0]["config"]

        stored_flow = instance or self.context.get("instance")
        # Every A/B step a live write keeps must split people, one restored from a revision included.
        # A staged draft or a stopped workflow changes no live edges, and publish or enable checks it later.
        if not is_draft:
            validate_ab_test_flow(actions, data.get("edges", stored_flow.edges if stored_flow else []), data["trigger"])

        # Store the exit condition that actually runs rather than reject one that never fires. The builder
        # shows the exit options only for event triggers, so a value kept from before a trigger change has
        # no control the author could use to clear it, and a rejection would block every save.
        exit_condition = data.get("exit_condition", instance.exit_condition if instance else None)
        runs = exit_condition_that_runs(data["trigger"].get("type"), exit_condition)
        if runs != exit_condition:
            data["exit_condition"] = runs

        # Some triggers are person-less ("row-scoped"): a synced warehouse row, a materialized view row,
        # and a Slack poster are all things no PostHog person is attached to. Person-dependent steps and
        # person-aware exit conditions would silently assume person data, so we block them here — the
        # serializer is the source of truth, so the API, MCP, and frontend can't bypass it. We force
        # exit_only_at_end since the other exit conditions re-evaluate trigger/conversion filters that
        # may reference person properties.
        if data["trigger"].get("type") in ROW_SCOPED_TRIGGER_TYPES:
            data["exit_condition"] = HogFlowExitCondition.ONLY_AT_END
            if not is_draft:
                offending_types = sorted(
                    {
                        action.get("type", "")
                        for action in actions
                        if action.get("type") in PERSON_DEPENDENT_ACTION_TYPES
                    }
                    | {
                        ADD_TO_STATIC_COHORT_TEMPLATE_ID
                        for action in actions
                        if (action.get("config") or {}).get("template_id") == ADD_TO_STATIC_COHORT_TEMPLATE_ID
                    }
                )
                if offending_types:
                    raise serializers.ValidationError(
                        {
                            "actions": (
                                "These step types rely on person data, which a "
                                f"{data['trigger'].get('type')} trigger has none of: "
                                f"{', '.join(offending_types)}"
                            )
                        }
                    )

        # Compute and store unique billable action types for efficient quota checking
        # Only track billable actions defined in BILLABLE_ACTION_TYPES
        billable_action_types = sorted(
            {action.get("type", "") for action in actions if action.get("type") in BILLABLE_ACTION_TYPES}
        )
        data["billable_action_types"] = billable_action_types

        # Web-builder drafts stay lenient; programmatic (MCP/API) callers get full validation even on
        # drafts — same posture as HogFlowActionSerializer, so a conversion filter that can't compile
        # (e.g. a cohort reference) fails at create rather than being silently stored.
        strict = _should_validate_strictly(self.context, self.context.get("is_draft"))

        # Graph wiring (dangling edges, branch-index range, abort_action, reachability) is enforced only on
        # the surgical /graph endpoint (which sets enforce_graph_structure and builds a clean graph by
        # construction). On every other save it's advisory: existing workflows carry pre-existing structural
        # corruption (stale branch edges from removed conditions, legacy null endpoints), and a normal edit —
        # even an unrelated one — must not be blocked by graph state the caller didn't introduce. We log it
        # for telemetry instead. The web builder's incomplete drafts (not strict) skip the check entirely.
        enforce_graph = self.context.get("enforce_graph_structure", False)
        if strict or enforce_graph:
            edges = data.get("edges", instance.edges if instance else [])
            try:
                warnings = validate_graph(actions, edges, abort_action=instance.abort_action if instance else None)
            except serializers.ValidationError as exc:
                if enforce_graph:
                    raise
                graph_errors = exc.detail.get("graph", []) if isinstance(exc.detail, dict) else [exc.detail]
                for error in graph_errors:
                    logger.warning(
                        "hog_flow_graph_structural_error",
                        error=str(error),
                        hog_flow_id=str(instance.id) if instance else None,
                    )
                warnings = []
            for warning in warnings:
                logger.info(
                    "hog_flow_graph_warning", warning=warning, hog_flow_id=str(instance.id) if instance else None
                )

        conversion = data.get("conversion")
        if conversion is not None:
            _compile_conversion(conversion, self.context, strict)

        return data


class HogFlowUpdateSerializer(HogFlowSerializer):
    origin_product = serializers.ChoiceField(
        choices=HogFlowOriginProduct.choices,
        read_only=True,
        allow_null=True,
        help_text="Product surface that owns this workflow. This value cannot change after creation.",
    )

    class Meta(HogFlowSerializer.Meta):
        # Set on create only.
        fields = [
            field for field in HogFlowSerializer.Meta.fields if field not in ("source_record", "entry_attempt_id")
        ]

    def validate(self, data: dict) -> dict:
        instance = cast(Optional[WorkflowEditState], self.instance)
        submitted_origin_product = self.initial_data.get("origin_product", serializers.empty)
        if (
            instance is not None
            and submitted_origin_product is not serializers.empty
            and submitted_origin_product != instance.origin_product
        ):
            raise serializers.ValidationError({"origin_product": "origin_product is set on create and cannot change."})
        return super().validate(data)


def set_workflow_enabled(*, team_id: int, user_id: int, workflow_id: uuid_mod.UUID, enabled: bool) -> str:
    """Flip a workflow between ``active`` and ``draft`` as ``user_id`` and return the new status.

    The same transition the lifecycle API tools make (enable is ``active``, disable is
    ``draft``); the scheduler fires only active workflows, so a disabled one stops at its
    next occurrence and keeps its schedule for when it is enabled again. Archived workflows
    are left alone. The user must hold editor access to the workflow, as in the API.
    Enabling validates the whole workflow the way an API activation does, so it lives with
    the serializer rather than behind the facade.
    """
    team = Team.objects.get(id=team_id)
    user_access_control = UserAccessControl(user=User.objects.get(id=user_id), team=team)
    if access_control_api.get_restricted_properties_with_group_type_index_for_team(
        team_id=team_id, user=user_access_control.user
    ):
        raise exceptions.PermissionDenied(CDPPropertyAccessPermission.message)
    hog_flow = get_team_workflow_edit_state(
        team_id=team_id, workflow_id=workflow_id, user_access_control=user_access_control, required_level="editor"
    )
    target = HogFlowState.ACTIVE if enabled else HogFlowState.DRAFT
    if hog_flow.status != target:

        def _validate_locked(locked: WorkflowEditState) -> dict[str, Any] | None:
            if locked.status == HogFlowState.ARCHIVED:
                raise WorkflowArchived()
            if locked.status == target:
                return None
            if not enabled:
                return {"status": target}
            serializer = HogFlowSerializer(
                locked,
                data={"status": target},
                partial=True,
                context={"team_id": team_id, "get_team": lambda: team, "user_id": user_id},
            )
            serializer.is_valid(raise_exception=True)
            return dict(serializer.validated_data)

        save_validated_workflow(team_id=team_id, hog_flow_id=hog_flow.id, validate=_validate_locked, user_id=user_id)
    return str(target)


GRAPH_OPERATION_TYPES = [
    "update_action",
    "add_action",
    "remove_action",
    "add_edge",
    "remove_edge",
    "replace_action_edges",
]

# Per-op required fields, validated in HogFlowGraphOperationSerializer.validate so a malformed op is
# rejected before any are applied (the whole batch is atomic).
_GRAPH_OPERATION_REQUIRED_FIELDS: dict[str, list[str]] = {
    "update_action": ["id", "patch"],
    "add_action": ["action"],
    "remove_action": ["id"],
    "add_edge": ["edge"],
    "remove_edge": ["edge"],
    "replace_action_edges": ["id", "edges"],
}


class HogFlowGraphOperationSerializer(serializers.Serializer):
    op = serializers.ChoiceField(
        choices=GRAPH_OPERATION_TYPES,
        help_text=(
            "Graph edit. update_action {id, patch}: deep-merge patch into the action's fields (a null leaf "
            "deletes that key) — the surgical path for tweaking one config value. add_action {action, edges?}: "
            "append a full action node, optionally wiring its edges in the same op. remove_action {id}: delete "
            "a node and reconnect its incoming edges to its first outgoer. add_edge {edge} / remove_edge "
            "{edge}: add or delete one edge. "
            "replace_action_edges {id, edges}: replace this action's outgoing edges with the given set "
            "(use when adding/removing branch conditions); incoming edges are left intact."
        ),
    )
    id = serializers.CharField(
        required=False, help_text="Action id. Required for update_action, remove_action, replace_action_edges."
    )
    patch = serializers.JSONField(
        required=False,
        help_text=(
            "update_action only. Partial action fields, deep-merged into the existing action; a null leaf "
            "deletes that key. e.g. {config: {inputs: {subject: {value: 'Hi'}}}} changes only that input."
        ),
    )
    action = serializers.JSONField(
        required=False,
        help_text="add_action only. A full action node {id, name, type, config, ...}; same shape as in actions.",
    )
    edge = HogFlowEdgeSerializer(
        required=False, help_text="add_edge / remove_edge only. The edge {from, to, type, index?}."
    )
    edges = serializers.ListField(
        child=HogFlowEdgeSerializer(),
        required=False,
        help_text=(
            "replace_action_edges: the complete set of the action's outgoing edges (incoming edges are "
            "preserved). add_action: optional edges to wire the new node in the same op."
        ),
    )

    def validate(self, data):
        op = data["op"]
        missing = [field for field in _GRAPH_OPERATION_REQUIRED_FIELDS[op] if data.get(field) is None]
        if missing:
            raise serializers.ValidationError(f"op '{op}' requires: {', '.join(missing)}")
        if op == "update_action" and not isinstance(data.get("patch"), dict):
            raise serializers.ValidationError("update_action 'patch' must be an object")
        if op == "add_action" and not isinstance(data.get("action"), dict):
            raise serializers.ValidationError("add_action 'action' must be an object")
        return data


class HogFlowGraphUpdateSerializer(serializers.Serializer):
    base_updated_at = serializers.DateTimeField(
        required=False,
        help_text=(
            "Optimistic concurrency: the updated_at (or draft_updated_at) last loaded. If the stored "
            "graph is newer, the patch is rejected with 409 instead of clobbering a concurrent edit."
        ),
    )
    operations = serializers.ListField(
        child=HogFlowGraphOperationSerializer(),
        allow_empty=False,
        help_text=(
            "Ordered graph edits applied atomically to a draft workflow: the stored graph is read, the ops "
            "are applied in order, the result is fully validated, and it's saved only if valid — otherwise the "
            "workflow is unchanged. Reference nodes/edges by id so you never resend the whole graph. The full "
            "updated workflow is returned."
        ),
    )


class EmailStepSender(models.TextChoices):
    SANDBOX = "sandbox", "sandbox"
    OWN = "own", "own"


class HogFlowActionEmailUpdateSerializer(serializers.Serializer):
    base_updated_at = serializers.DateTimeField(
        required=False,
        help_text=(
            "Optimistic concurrency: the updated_at (or draft_updated_at) last loaded. If the stored "
            "workflow is newer, the patch is rejected with 409 instead of clobbering a concurrent edit."
        ),
    )
    operations = LengthFirstListField(
        child=DesignOperationSerializer(),
        required=False,
        allow_empty=False,
        max_length=100,
        help_text=(
            "Ordered design edits applied atomically to this step's email design - the same operations as "
            "the email template patch. The result is re-rendered to HTML server-side, so the sent email "
            "always matches the patched design."
        ),
    )
    email_patch = serializers.JSONField(
        required=False,
        help_text=(
            "Partial email fields deep-merged into the step's email (a null leaf deletes the key): subject, "
            "preheader, text, to, from, replyTo, cc, bcc. The sender is from: {integrationId, email?, name?}, "
            "where email and name are optional templated overrides resolved per invocation; the address must "
            "resolve to the selected sender's verified domain or the send fails. A PostHog test sender step (type "
            "email_sandbox) takes only subject, preheader, text and to. The design is edited via "
            "operations. In an email written as a document, a text set here is kept only when the document sets "
            "attrs.ownPlainText to true; otherwise the next document edit writes it again from the document."
        ),
    )
    sender = serializers.ChoiceField(
        choices=EmailStepSender.choices,
        required=False,
        help_text=(
            "Switch the step's sender. 'sandbox' moves it to the PostHog test sender, which sends only to "
            "verified members of the organization and needs no verified domain; it is set up for the project "
            "on first use. 'own' moves a PostHog test sender step back to one of the project's verified senders, named in "
            "email_patch.from.integrationId. The step keeps its id, recipient, content and category."
        ),
    )
    drop_own_sender_settings = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "With sender 'sandbox': drop the settings the PostHog test sender can't keep (custom from address or "
            "name, several senders, replyTo, cc, bcc, turned-off tracking, turned-off run_link_tag_enabled, UTM tags). "
            "Without it, the switch is refused and the error lists them, so confirm with the user before setting it."
        ),
    )

    def validate_email_patch(self, value: Any) -> dict:
        if not isinstance(value, dict) or not value:
            raise serializers.ValidationError("email_patch must be a non-empty object")
        blocked = [key for key in ("design", "html") if key in value]
        if blocked:
            raise serializers.ValidationError(
                f"email_patch can't set {', '.join(blocked)}: edit the design via operations, and html is "
                "re-rendered from the design on every change."
            )
        return value

    def validate(self, data: Any) -> Any:
        if not data.get("operations") and not data.get("email_patch") and not data.get("sender"):
            raise serializers.ValidationError("Provide operations, email_patch and/or sender.")
        sender_id = _patched_sender_id(data.get("email_patch"))
        if data.get("sender") == "own" and (not isinstance(sender_id, int) or isinstance(sender_id, bool)):
            raise serializers.ValidationError(
                {"sender": "Name the verified sender to switch to in email_patch.from.integrationId."}
            )
        return data


def _patched_sender_id(email_patch: Any) -> Any:
    sender = email_patch.get("from") if isinstance(email_patch, dict) else None
    return sender.get("integrationId") if isinstance(sender, dict) else None


def _patched_sender_ids(email_patch: Any) -> list[Any]:
    sender = email_patch.get("from") if isinstance(email_patch, dict) else None
    rotation = (sender.get("integrationIds") if isinstance(sender, dict) else None) or []
    return [_patched_sender_id(email_patch), *(rotation if isinstance(rotation, list) else [rotation])]


def _refuse_unusable_email_senders(actions: list[dict], *, team_id: int) -> None:
    # The opt-out keeps a senderless step off the test sender, so without this every send of it would fail.
    problems: list[str] = [
        f'The "{step_action.get("name") or "Email"}" step has no sender, so its emails would fail. Choose a verified sender.'
        for step_action in actions
        if step_action.get("type") == "function_email"
        and isinstance(step_action.get("config"), dict)
        and step_action["config"].get("run_link_tag_enabled") is False
        and not email_step_sender_ids(step_action)
    ]
    for step in unusable_email_steps(actions, team_id=team_id):
        if step.has_no_sender:
            continue
        sender = step.senders[0]
        if sender.unverified:
            url = absolute_uri(f"/project/{team_id}/workflows/channels/email/{sender.sender_id}")
            problems.append(
                f'The "{step.name}" step sends from a sender whose domain isn\'t verified yet, so its emails '
                f"would fail. Verify the domain at {url}, or choose a verified sender."
            )
        else:
            problems.append(f"The \"{step.name}\" step's email sender can't be found. Choose another sender.")
    if problems:
        raise serializers.ValidationError({"actions": " ".join(problems)})


def _all_verified(sender_ids: list[Any], verified: frozenset[int]) -> bool:
    return all(
        isinstance(sender_id, int) and not isinstance(sender_id, bool) and sender_id in verified
        for sender_id in sender_ids
    )


def _locate_action_email_value(actions: list[dict], action_id: str) -> dict:
    target = next((a for a in actions if isinstance(a, dict) and a.get("id") == action_id), None)
    if target is None:
        raise exceptions.ValidationError({"action_id": f"Action '{action_id}' not found in this workflow."})
    if target.get("type") not in ("function_email", SANDBOX_EMAIL_ACTION_TYPE):
        raise exceptions.ValidationError(
            {
                "action_id": f"Action '{action_id}' is a '{target.get('type')}' step. "
                "Only function_email and email_sandbox steps carry an email."
            }
        )
    inputs = (target.get("config") or {}).get("inputs")
    email_input = inputs.get("email") if isinstance(inputs, dict) else None
    value = email_input.get("value") if isinstance(email_input, dict) else None
    if not isinstance(value, dict):
        raise exceptions.ValidationError(
            {
                "action_id": f"Action '{action_id}' has no email content yet. Set the full "
                "config.inputs.email.value with a graph update_action first."
            }
        )
    return value


@dataclasses.dataclass(frozen=True, kw_only=True)
class _RenderedActionEmailDesign:
    # The design the ops were applied to, kept so the in-lock apply can detect a concurrent edit.
    base_design: dict
    design: dict
    html: str
    # Set when the edit was to the editor document, whose plain text is written again with it.
    text: Optional[str] = None


def _render_action_email_operations(
    actions: list[dict], action_id: str, operations: list[dict], *, team_id: int
) -> _RenderedActionEmailDesign:
    # The design half of an email edit: ops applied to the step's design and the result rendered to
    # HTML. Split from _apply_action_email_edit because rendering is a synchronous Unlayer HTTP call
    # (up to 30s) that must run before the caller takes the row lock, never under it.
    value = _locate_action_email_value(actions, action_id)
    design = value.get("design")
    if not isinstance(design, dict):
        raise exceptions.ValidationError(
            {
                "operations": "This step's email has no editable design JSON to patch. Set the full "
                "config.inputs.email.value.design with a graph update_action first, then use surgical "
                "operations."
            }
        )
    edited_email = edit_document_email(value, operations, team_id=team_id)
    if edited_email is not None:
        _charge_rendered_email(
            {}, _rendered_size({"html": edited_email.html, "text": edited_email.text, "design": edited_email.design})
        )
        return _RenderedActionEmailDesign(
            base_design=design, design=edited_email.design, html=edited_email.html, text=edited_email.text
        )
    edited = apply_email_design_operations(design, operations)
    new_design = edited.design
    for warning in edited.warnings:
        logger.info("hog_flow_action_email_design_warning", warning=warning, action_id=action_id)
    try:
        html = render_email_design_html(new_design)
    except EmailDesignRenderingNotConfigured:
        raise exceptions.ValidationError(
            {
                "operations": "Design rendering is not configured on this instance - an administrator "
                "must set UNLAYER_API_KEY to enable design editing."
            }
        )
    except EmailDesignRenderFailed as e:
        raise exceptions.ValidationError({"operations": f"Rendering the design to HTML failed: {e}"})
    return _RenderedActionEmailDesign(base_design=design, design=new_design, html=html)


_SANDBOX_EMAIL_PATCH_KEYS = frozenset({"subject", "preheader", "text", "to"})


def _apply_action_email_edit(
    actions: list[dict],
    action_id: str,
    email_patch: dict,
    rendered: Optional[_RenderedActionEmailDesign],
    *,
    sender: Optional[str] = None,
    drop_own_sender_settings: bool = False,
) -> list[dict]:
    # Twin of apply_graph_operations for one email step: returns a new actions list with the step's
    # email value patched (the pre-rendered design installed, then the field merge).
    new_actions = deepcopy(actions)
    _locate_action_email_value(new_actions, action_id)
    index = next(i for i, a in enumerate(new_actions) if isinstance(a, dict) and a.get("id") == action_id)
    if sender == "own" and new_actions[index]["type"] == SANDBOX_EMAIL_ACTION_TYPE:
        if not written_in_liquid(new_actions[index]):
            raise exceptions.ValidationError(
                {
                    "sender": "This step is written in Hog, and steps on the project's own senders use Liquid. "
                    "Add a new email step in Liquid on that sender, then remove this one."
                }
            )
        new_actions[index] = to_own_email_action(new_actions[index], _patched_sender_id(email_patch))
    elif new_actions[index]["type"] == SANDBOX_EMAIL_ACTION_TYPE:
        own_only = sorted(set(email_patch) - _SANDBOX_EMAIL_PATCH_KEYS)
        if own_only:
            raise exceptions.ValidationError(
                {
                    "email_patch": f"A PostHog test sender step can't set {', '.join(own_only)}. To send from one of "
                    "the project's own senders, set sender: 'own' with email_patch.from.integrationId."
                }
            )
    value = _locate_action_email_value(new_actions, action_id)

    if rendered is not None:
        # The render ran before the caller took the row lock, against the state read back then. A
        # design that moved in between means the ops were applied to a stale tree, so conflict and
        # let the caller re-read rather than silently overwrite the concurrent edit.
        if value.get("design") != rendered.base_design:
            raise StaleWorkflowUpdateError()
        value["design"] = rendered.design
        value["html"] = rendered.html
        # A document that keeps its own plain text keeps the text stored now, not the one read before the lock.
        doc_attrs = (((rendered.design.get("emailDocument") or {}).get("doc") or {}).get("attrs")) or {}
        keeps_own_text = doc_attrs.get("ownPlainText") is True and isinstance(value.get("text"), str) and value["text"]
        if rendered.text is not None and not keeps_own_text:
            value["text"] = rendered.text

    if email_patch:
        deep_merge(value, email_patch)

    if sender == "sandbox" and new_actions[index]["type"] == "function_email":
        new_actions[index] = _switched_to_sandbox(new_actions[index], drop_own_sender_settings)

    return new_actions


def _switched_to_sandbox(action: dict, drop_own_sender_settings: bool) -> dict:
    if not valid_sandbox_action_id(action.get("id")):
        raise exceptions.ValidationError(
            {
                "sender": f"{INVALID_ACTION_ID} Add a new email step with such an ID on the PostHog test sender, "
                "then remove this one."
            }
        )
    if is_sensitive(action):
        raise exceptions.ValidationError(
            {
                "sender": "This step is sensitive, and the PostHog test sender would store its email. "
                "Keep it on one of the project's own senders."
            }
        )
    dropped = own_only_settings(action)
    if dropped and not drop_own_sender_settings:
        raise exceptions.ValidationError(
            {
                "sender": f"The PostHog test sender can't keep these settings: {', '.join(dropped)}. Clear them first, "
                "or send drop_own_sender_settings: true to drop them."
            }
        )
    return to_sandbox_action(action)


class HogFlowTestConfigurationSerializer(HogFlowSerializer):
    # Generated clients validate this override against its schema, and a response-only field there would
    # make them reject an override that omits it.
    class Meta(HogFlowSerializer.Meta):
        fields = [
            name
            for name in HogFlowSerializer.Meta.fields
            if name not in ("warnings", "entry_attempt_id", "kind", "channels")
        ]


class HogFlowInvocationSerializer(serializers.Serializer):
    configuration = HogFlowTestConfigurationSerializer(
        write_only=True, required=False, help_text="Optional override; omit to use saved definition."
    )
    globals = serializers.DictField(
        write_only=True,
        help_text=(
            "Test trigger payload: {event, person, groups}. event is required for every trigger type. Shape it like "
            "the trigger's real payload: an event matching the trigger filters for event triggers, or for an "
            "internal-event trigger an event named in its filters.events (e.g. $slack_message_received with Slack "
            "properties like channel, user, text, ts) and no person."
        ),
    )
    mock_async_functions = serializers.BooleanField(
        default=True,
        write_only=True,
        help_text="True (default) mocks HTTP/email/SMS. False fires real side effects.",
    )
    current_action_id = serializers.CharField(
        write_only=True,
        required=False,
        help_text=(
            "Start execution from this action ID instead of the trigger. Each test run executes a single node and "
            "returns the next action id."
        ),
    )
    message_template_id = serializers.CharField(
        write_only=True,
        required=False,
        help_text=(
            "The saved message template this test sends. Needs current_action_id to name a PostHog test sender "
            "step in the configuration of the request, so it can't be combined with use_draft. The test is refused "
            "when the template is protected (sensitive), or when it is transactional and in a marketing category. "
            "The step sends in the template's saved message category, as transactional for a transactional "
            "template, whatever category the step names."
        ),
    )
    use_draft = serializers.BooleanField(
        default=False,
        write_only=True,
        help_text=(
            "Test the workflow's staged draft instead of its live config. Set this only when workflows-get "
            "returns a non-null 'draft'; it can't be combined with an explicit configuration override."
        ),
    )

    def validate_globals(self, value: dict[str, Any]) -> dict[str, Any]:
        # The executor refuses a test run without an event, so refuse it here with a reason the caller can act on.
        if not isinstance(value.get("event"), dict):
            raise serializers.ValidationError(
                "globals.event is required for every trigger type: an object like {event, distinct_id, properties}. "
                "For an event trigger, use an event that matches the trigger filters.",
                code="missing_event",
            )
        return value


class HogFlowPublishRequestSerializer(serializers.Serializer):
    confirm = serializers.BooleanField(
        default=False,
        help_text=(
            "False (default) previews the publish: returns the impact on people in-flight without changing "
            "anything. True applies the staged draft to the live workflow."
        ),
    )
    confirm_token = serializers.CharField(
        required=False,
        help_text=(
            "From the preview response — required when confirm=true. Expires after 15 minutes, and any "
            "draft edit invalidates it (409), so you always publish the exact draft you previewed."
        ),
    )
    sandbox_sender_warned = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text=(
            "With confirm=true, whether the preview's moves_to_sandbox_sender warning was shown. False refuses "
            "the publish (409) when the live workflow changed so that it now moves steps onto the PostHog test "
            "sender. Omit it to skip that check."
        ),
    )


class HogFlowPublishImpactMoveTargetSerializer(serializers.Serializer):
    action_id = serializers.CharField(help_text="Id of the surviving step runs will continue at.")
    name = serializers.CharField(help_text="Name of the surviving step.")


class HogFlowInFlightSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        allow_null=True,
        help_text="About how many runs are in flight (parked on a delay or wait, or executing). Null when the count is unavailable.",
    )
    by_action = serializers.DictField(
        child=serializers.IntegerField(),
        allow_null=True,
        help_text="In-flight runs keyed by the id of the step they are on. Null when the count is unavailable.",
    )
    position_unknown = serializers.IntegerField(
        allow_null=True,
        help_text="In-flight runs whose current step could not be read. Null when the count is unavailable.",
    )


class HogFlowPublishImpactDeletedStepSerializer(serializers.Serializer):
    action_id = serializers.CharField(help_text="Id of the step this publish deletes.")
    name = serializers.CharField(help_text="Name of the deleted step.")
    runs = serializers.IntegerField(
        allow_null=True,
        help_text="About how many in-flight runs are parked on this step. Null when the count is unavailable.",
    )
    moves_to = HogFlowPublishImpactMoveTargetSerializer(
        allow_null=True,
        help_text="Where those runs continue (skip-forward). Null when nothing downstream survives.",
    )
    exits = serializers.BooleanField(
        help_text="True when runs parked here exit the workflow instead of moving forward."
    )


class HogFlowPublishImpactEmptyVariableSerializer(serializers.Serializer):
    variable = serializers.CharField(help_text="Variable that renders empty for runs already past its producer.")
    set_by = serializers.CharField(
        allow_null=True,
        help_text="Id of the new action that sets it; null when the draft newly declares it as a workflow variable.",
    )
    referenced_by = serializers.ListField(
        child=serializers.CharField(),
        help_text="Ids of steps whose content references the variable.",
    )


class HogFlowPublishImpactScheduleConflictSerializer(serializers.Serializer):
    schedule_id = serializers.CharField(help_text="Schedule whose variable overrides reference removed variables.")
    variables = serializers.ListField(
        child=serializers.CharField(),
        help_text="Override keys the draft no longer declares as workflow variables.",
    )


class HogFlowPublishImpactSerializer(serializers.Serializer):
    deleted_steps = HogFlowPublishImpactDeletedStepSerializer(
        many=True,
        help_text="Per deleted step: how many runs are parked there and where they go. Empty for content-only edits.",
    )
    position_unknown = serializers.IntegerField(
        allow_null=True,
        help_text="In-flight runs whose current step is unknown. Null when the count is unavailable.",
    )
    empty_variables = HogFlowPublishImpactEmptyVariableSerializer(
        many=True,
        help_text="Variables that render empty for runs predating their producer.",
    )
    schedule_conflicts = HogFlowPublishImpactScheduleConflictSerializer(
        many=True,
        help_text="Schedules overriding variables the draft removes.",
    )


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _step_counts_or_none(value: Any) -> Optional[dict[str, int]]:
    if not isinstance(value, dict) or any(_int_or_none(count) is None for count in value.values()):
        return None
    return value


class HogFlowPublishResponseSerializer(serializers.Serializer):
    published = serializers.BooleanField(help_text="Whether the draft was applied to the live workflow.")
    in_flight_runs = serializers.IntegerField(
        allow_null=True,
        help_text=(
            "Runs currently in flight (parked on waits/delays or executing) that will follow the new config "
            "once published. Null when the count is unavailable."
        ),
    )
    draft_updated_at = serializers.DateTimeField(
        allow_null=True,
        help_text="The staged draft's timestamp, for reference; publishing is confirmed via confirm_token.",
    )
    confirm_token = serializers.CharField(
        allow_null=True,
        help_text="Echo this back with confirm=true to publish the previewed draft. Only set on previews.",
    )
    impact = HogFlowPublishImpactSerializer(
        allow_null=True,
        help_text="What publishing does to people in-flight. Only set on previews; counts are approximate.",
    )
    moves_to_sandbox_sender = serializers.BooleanField(
        allow_null=True,
        help_text=(
            "Whether publishing moves email steps of the enabled workflow onto the PostHog test sender, which "
            "reaches only verified members of the organization. Only set on previews."
        ),
    )
    workflow = HogFlowSerializer(
        required=False,
        allow_null=True,
        help_text="The workflow after publishing (only set when published=true).",
    )


class HogFlowRevisionBasicSerializer(serializers.Serializer):
    version = serializers.IntegerField(read_only=True, help_text="Workflow version this snapshot was published as.")
    created_at = serializers.DateTimeField(read_only=True, help_text="When this version was published.")
    # allow_null: the first tracked write bootstraps a snapshot of the pre-existing live content,
    # which has no author.
    created_by = UserBasicSerializer(read_only=True, allow_null=True)


class HogFlowRevisionSerializer(HogFlowRevisionBasicSerializer):
    content = serializers.JSONField(
        read_only=True,
        help_text="Full snapshot of the workflow's content fields (actions, edges, trigger, etc.) at this version.",
    )


class HogFlowRevisionRestoreRequestSerializer(serializers.Serializer):
    overwrite = serializers.BooleanField(
        default=False,
        help_text=(
            "Replace the open staged draft with this revision's content. Without it, restoring while "
            "a draft is open returns 409."
        ),
    )
    expected_draft_updated_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "The draft_updated_at of the staged draft this overwrite was confirmed against. If a draft "
            "exists with a different stamp (it was staged or edited since the confirmation was shown), "
            "the restore returns 409 instead of overwriting it. Omit to overwrite unconditionally."
        ),
    )


# `trigger` and `abort_action` are read-only on the workflow serializer, so publish would drop them.
PROPOSAL_CONTENT_FIELDS = tuple(field for field in DRAFT_CONTENT_FIELDS if field not in ("trigger", "abort_action"))


# Their items reach helpers that read each item as a mapping, so anything else has to fail here as a 400.
PROPOSAL_LIST_OF_OBJECT_FIELDS = ("actions", "edges", "variables")

# 1.0 is either every message or one of them; only the producer knows which.
EVIDENCE_UNITS = ("rate", "count")

WORKFLOW_PROPOSAL_CONTENT_SCHEMA = {
    "type": "object",
    "additionalProperties": True,
    "description": (
        "Only the content fields the proposal changes. Valid keys: "
        f"{', '.join(PROPOSAL_CONTENT_FIELDS)}. Each value has the same shape as on the workflow itself."
    ),
}


@extend_schema_field(WORKFLOW_PROPOSAL_CONTENT_SCHEMA)
class WorkflowProposalContentField(serializers.JSONField):
    # Lenient at write time, like a restored revision: publish is what revalidates the staged
    # content strictly and recompiles bytecode.
    pass


WORKFLOW_PROPOSAL_EVIDENCE_SCHEMA = {
    "type": "object",
    "additionalProperties": True,
    "description": (
        "The numbers behind the proposal, read back by name. Five keys are required: `metric`, the "
        "metric name; `current_value`, its value as a number (a rate as a fraction, 0.0865, never a "
        "string); `unit`, either `rate` or `count`, since 1.0 is either every message or one of them; "
        "`n`, the denominator that value was computed over; and `guardrails`, a list of "
        "{metric, value, n, unit} counter-metrics read over the same window, empty only if none apply. "
        "PostHog then reads the step's own metrics at `base_version` when the suggestion is filed and stores "
        "them under `measured`; the page shows that reading and flags a disagreement with yours. "
        "Also conventional: target_value, window (a relative one such as `-7d`, or an ISO 8601 "
        "interval `start/end` with offsets, which PostHog reads back exactly), query, app_source_id. "
        "A rate with no denominator lets a reviewer mistake noise for a result, a target with no "
        "counter-metrics hides a change that lifts one number by harming another, and a number under a "
        "key of your own reads to a person as no evidence at all."
    ),
}


@extend_schema_field(WORKFLOW_PROPOSAL_EVIDENCE_SCHEMA)
class WorkflowProposalEvidenceField(serializers.JSONField):
    pass


class SuggestionsScoutStatus(models.TextChoices):
    RUNNING = "running"
    PAUSED_BY_USER = "paused_by_user"
    PAUSED_BY_SYSTEM = "paused_by_system"
    DRY_RUN = "dry_run"
    NOT_RUNNING = "not_running"


class SuggestionsSampleSerializer(serializers.Serializer):
    reached = serializers.BooleanField(
        read_only=True,
        help_text="Whether an email step of the live version has enough sends, over enough time, for PostHog to "
        "judge it. Only tracked sends count unless `reads_conversion` is true.",
    )
    tracked_sends = serializers.IntegerField(
        read_only=True,
        help_text="Tracked sends (sends with open tracking on) from the live version's busiest email step in the "
        "last 7 days.",
    )
    sends = serializers.IntegerField(
        read_only=True,
        help_text="All sends, with open tracking on or off, from the live version's busiest email step in the last "
        "7 days.",
    )
    reads_conversion = serializers.BooleanField(
        read_only=True,
        help_text="Whether PostHog can read this workflow's conversion goal. When true, sends without open tracking "
        "count toward `required_sends` too, because suggestions can aim at conversion instead of opens.",
    )
    required_sends = serializers.IntegerField(
        read_only=True,
        help_text="Sends an email step needs before PostHog judges it: tracked sends, or all sends when "
        "`reads_conversion` is true.",
    )
    version_live_since = serializers.DateTimeField(
        read_only=True, help_text="When the live version was published. PostHog waits 48 hours before judging it."
    )


class SuggestionsScheduleSerializer(serializers.Serializer):
    last_checked_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Roughly when the project's suggestions scout last checked its workflows. Null before its first check.",
    )
    next_check_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Roughly when the scout checks next. Null before its first check, or when a custom schedule or a "
        "backoff decides it.",
    )


class HogFlowOptimizationSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(help_text="Whether PostHog may suggest changes to this workflow.")
    scout_status = serializers.ChoiceField(
        choices=SuggestionsScoutStatus.choices,
        read_only=True,
        help_text="Whether the project's suggestions scout runs. A paused scout files no suggestions, even for "
        "workflows that have suggestions on. A scout in dry run runs but files nothing until someone turns on "
        "writing to the inbox in its scout settings.",
    )
    sample = SuggestionsSampleSerializer(
        read_only=True,
        allow_null=True,
        help_text="How close the live version is to the sample PostHog needs before it suggests anything. Null "
        "while suggestions are on but the scout is not running, or when the workflow has no email step.",
    )
    schedule = SuggestionsScheduleSerializer(
        read_only=True,
        allow_null=True,
        help_text="When the project's suggestions scout last checked and checks next. Null unless the scout is "
        "running.",
    )


# Why turning suggestions on would leave the project without a scout, worded for the person who tried.
SUGGESTIONS_REFUSAL_MESSAGES: dict[str, str] = {
    "at_limit": "This project already runs as many scouts as it can. Turn one off in scout settings, then try again.",
    "no_skill_access": "You need editor access to skills to turn on suggestions. Ask a project admin for access.",
    "ai_not_approved": "Suggestions use AI, and your organization hasn't approved AI data processing. "
    "An organization admin can approve it in organization settings.",
    "not_skill_author": "Suggestions run as the person who wrote this project's workflows scout. "
    "Ask them or a project admin to turn on suggestions.",
    "key_cannot_grant": "This API key can't turn on suggestions. Use a key with the hog_flow_proposal:write scope "
    "and access to the whole project.",
}


class WorkflowProposalSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    title = serializers.CharField(read_only=True, help_text="Short summary of the proposed change.")
    rationale = serializers.CharField(read_only=True, help_text="Why the producer thinks this change is worth making.")
    content = WorkflowProposalContentField(read_only=True)
    evidence = WorkflowProposalEvidenceField(read_only=True)
    step_id = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text=(
            "The workflow step this is about. Set for a change to one step: the evidence and the "
            "outcome then read that step's metrics, so a change to one email in a sequence is not "
            "measured against the rest. Null only for a change that spans the workflow, such as its "
            "exit condition or a step being taken out, which is measured on the workflow's own numbers."
        ),
    )
    base_version = serializers.IntegerField(
        read_only=True,
        help_text=(
            "Live workflow version this was authored against. Approving compares the steps and fields "
            "this changes against that version to tell whether somebody else already changed them."
        ),
    )
    is_stale = serializers.SerializerMethodField(
        help_text=(
            "Whether approving this would undo an edit made since it was proposed. False while the "
            "workflow only changed elsewhere, because approving merges only what the proposal changes."
        )
    )

    status = serializers.ChoiceField(choices=WorkflowProposalStatus.choices, read_only=True)
    source_id = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Stable id of the producing agent run or finding, e.g. 'run:<run id>:finding:<finding id>'.",
    )
    created_at = serializers.DateTimeField(read_only=True)
    resolved_at = serializers.DateTimeField(read_only=True, allow_null=True)
    resolved_by = UserBasicSerializer(read_only=True, allow_null=True)
    applied_version = serializers.IntegerField(
        read_only=True, allow_null=True, help_text="Workflow version the approved change went live as."
    )
    rejection_reason = serializers.CharField(
        read_only=True,
        help_text="Why the person who rejected this suggestion rejected it, or empty when they gave no reason.",
    )

    @extend_schema_field(serializers.BooleanField)
    def get_is_stale(self, proposal: WorkflowProposalRecord) -> bool:
        hog_flow = self.context["hog_flow"]
        if (hog_flow.version or 0) <= proposal.base_version:
            return False
        # One revision read per base version, shared across the page.
        cache = self.context.setdefault("proposal_conflicts", {})
        key = (hog_flow.id, proposal.base_version, json.dumps(proposal.content, sort_keys=True))
        if key not in cache:
            cache[key] = proposal_conflicts(team_id=hog_flow.team_id, hog_flow_id=hog_flow.id, proposal_id=proposal.id)
        return bool(cache[key])


class WorkflowProposalCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=200, help_text="Short summary of the proposed change.")
    rationale = serializers.CharField(help_text="Why this change is worth making, in prose a human reads.")
    content = WorkflowProposalContentField(
        help_text=(
            "Only the workflow content fields this proposal changes. Approving merges them over the live "
            "content to build the staged draft, so unrelated parts of the workflow stay as they are. "
            "In `actions`, send each step you change with its `id` and only the fields you change; they "
            "merge into the live step, and a null field deletes it."
        )
    )
    evidence = WorkflowProposalEvidenceField(
        required=False,
        help_text="The metric numbers behind the proposal, so a human can judge it without re-deriving them.",
    )
    base_version = serializers.IntegerField(
        min_value=1,
        help_text=(
            "Workflow version this was authored against, as read from the workflow. It is the snapshot "
            "approve compares against to tell whether someone edited the same steps or fields since, "
            "and a defaulted version would read as current however long the producer took."
        ),
    )
    step_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=200,
        help_text=(
            "The step this is about. Send it for a change to one step: both the evidence and the outcome "
            "then read that step's metrics, so a change to one email in a sequence is not measured "
            "against the rest. Leave it out only for a change that spans the workflow, such as its exit "
            "condition or a step being taken out, which is measured on the workflow's own numbers."
        ),
    )
    source_id = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=200,
        help_text=(
            "Stable id of the producing agent run or finding. Posting the same one twice returns the "
            "existing proposal instead of creating a duplicate."
        ),
    )

    def validate_evidence(self, value: Any) -> dict:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise exceptions.ValidationError(
                "Send `evidence` as an object whose fields name the metric and its reading, not a bare value."
            )
        if not value:
            return {}
        # The panel reads these back by name; a producer's own key would render as "no data".
        if not isinstance(value.get("metric"), str) or not value["metric"].strip():
            raise exceptions.ValidationError(
                "Include `metric`, the name of the metric this suggestion is about, as a string."
            )
        if not isinstance(value.get("current_value"), int | float) or isinstance(value.get("current_value"), bool):
            raise exceptions.ValidationError(
                "Include `current_value`, the metric's current value as a number. Send a rate as a "
                "fraction (0.0865), not as a string ('8.65%')."
            )
        if value.get("unit") not in EVIDENCE_UNITS:
            raise exceptions.ValidationError(
                f"Include `unit`, one of: {', '.join(EVIDENCE_UNITS)}. Without it the panel cannot tell "
                "a rate of 1.0 from a count of 1, and would show the count as 100%."
            )
        if not isinstance(value.get("n"), int) or isinstance(value.get("n"), bool):
            raise exceptions.ValidationError(
                "Include `n`, the number of observations behind current_value. A rate without its "
                "denominator cannot be judged."
            )
        if not isinstance(value.get("guardrails"), list):
            raise exceptions.ValidationError(
                "Include `guardrails`: a list of {metric, value, n, unit} counter-metrics read over the "
                "same window, so a change that lifts the target by harming something else is visible. "
                "Send an empty list only if none apply."
            )
        for guardrail in value.get("guardrails") or []:
            if not isinstance(guardrail, dict) or "metric" not in guardrail:
                raise exceptions.ValidationError("Each guardrail needs at least a `metric` name.")
            if guardrail.get("unit") not in EVIDENCE_UNITS:
                raise exceptions.ValidationError(
                    f"Guardrail `{guardrail['metric']}` needs a `unit`, one of: {', '.join(EVIDENCE_UNITS)}."
                )
        return value

    def validate_content(self, value: Any) -> dict:
        if not isinstance(value, dict) or not value:
            raise exceptions.ValidationError("Provide at least one workflow content field to change.")
        unknown = sorted(set(value) - set(PROPOSAL_CONTENT_FIELDS))
        if unknown:
            raise exceptions.ValidationError(
                f"Unknown content field(s): {', '.join(unknown)}. Valid fields: {', '.join(PROPOSAL_CONTENT_FIELDS)}."
            )
        for field in PROPOSAL_LIST_OF_OBJECT_FIELDS:
            if field not in value:
                continue
            items = value[field]
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise exceptions.ValidationError(f"`{field}` must be a list of objects.")
        for field in PROPOSAL_MERGE_BY_ID_FIELDS:
            _validate_merge_keys(field, value.get(field))
        return value


class WorkflowProposalApproveRequestSerializer(serializers.Serializer):
    overwrite = serializers.BooleanField(
        default=False,
        help_text=(
            "Replace the open staged draft with this proposal's content. Without it, approving while a "
            "draft is open returns 409."
        ),
    )
    expected_draft_updated_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "The draft_updated_at of the staged draft this overwrite was confirmed against. A draft with "
            "a different stamp returns 409 instead of being overwritten. Omit to overwrite unconditionally."
        ),
    )


class WorkflowProposalRejectRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=2000,
        help_text=(
            "Why this suggestion is wrong for this workflow, in a sentence. Optional. The producer reads "
            "it before suggesting again, so a reason stops the same idea coming back in other words."
        ),
    )


def _flatten_graph_errors(error: serializers.ValidationError) -> list[str]:
    detail = error.detail
    if isinstance(detail, dict):
        return [str(message) for messages in detail.values() for message in messages]
    return [str(message) for message in detail]


class WorkflowProposalMetricSerializer(serializers.Serializer):
    metric = serializers.CharField(help_text="What was measured, e.g. 'email open rate'.")
    value = serializers.FloatField(
        allow_null=True, help_text="The rate over the window, or null when there was nothing to divide."
    )
    n = serializers.IntegerField(help_text="Observations the rate was computed over.")
    below_minimum_sample = serializers.BooleanField(
        help_text="True when n is too small for the rate to mean anything. Show it labelled, not as a finding."
    )


class WorkflowVersionChangeSerializer(serializers.Serializer):
    step_name = serializers.CharField(
        allow_null=True, help_text="Step the field belongs to, or null for a workflow field."
    )
    field = serializers.CharField(help_text="What changed, as a person reads it, e.g. 'email > subject'.")
    before = serializers.CharField(allow_null=True, help_text="Value in the version before this one.")
    after = serializers.CharField(allow_null=True, help_text="Value this version published.")
    from_suggestion = serializers.BooleanField(help_text="Whether the suggestion is what changed this field.")


class WorkflowProposalVersionOutcomeSerializer(serializers.Serializer):
    version = serializers.IntegerField(help_text="Workflow version these numbers belong to.")
    applied = serializers.BooleanField(required=False, help_text="Whether the suggestion went live as this version.")
    proposed_against = serializers.BooleanField(
        required=False, help_text="Whether the suggestion was written against this version."
    )
    carries_change = serializers.BooleanField(
        required=False, help_text="Whether this version still holds what the suggestion changed."
    )
    other_changes = serializers.BooleanField(
        required=False,
        help_text="Whether this version also changed something the suggestion did not, which the numbers cannot separate.",
    )
    changes = WorkflowVersionChangeSerializer(
        many=True, required=False, help_text="What this version changed against the version before it."
    )
    published_at = serializers.DateTimeField(allow_null=True, required=False, help_text="When this version went live.")
    published_by = UserBasicSerializer(allow_null=True, required=False, help_text="Who published this version.")
    versions = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text="Every version summed into these numbers. The after side runs on while later versions keep the change.",
    )
    target = WorkflowProposalMetricSerializer(help_text="The metric the suggestion aimed at.")
    secondary = WorkflowProposalMetricSerializer(
        required=False, help_text="The rate read beside the target, so a lift in one is visible against the other."
    )
    click_through = WorkflowProposalMetricSerializer(
        help_text="Click-through rate over the same window and denominator, since opens alone can move without clicks."
    )
    guardrails = WorkflowProposalMetricSerializer(
        many=True, help_text="Counter-metrics over the same window, so a harmful win is visible."
    )


class WorkflowProposalOutcomeSerializer(serializers.Serializer):
    versions = WorkflowProposalVersionOutcomeSerializer(
        many=True,
        help_text=(
            "Every published version around the change, each read over its own time live, so a later edit shows up "
            "as its own point rather than ending the comparison."
        ),
    )
    before = WorkflowProposalVersionOutcomeSerializer(
        allow_null=True, help_text="The version the change was proposed against."
    )
    after = WorkflowProposalVersionOutcomeSerializer(
        allow_null=True, help_text="The versions that carried the change. Null until the proposal is applied."
    )
    change_ended_at_version = serializers.IntegerField(
        allow_null=True,
        help_text="The version that changed what the suggestion changed, which is where the after side stops. Null while the change is still live.",
    )
    unavailable_guardrails = serializers.ListField(
        child=serializers.CharField(),
        help_text="Counter-metrics that cannot be read yet, named so their absence is not read as zero.",
    )


class ProposalAlreadyResolvedError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "This suggestion has already been resolved. Reload to see where it ended up."
    default_code = "proposal_already_resolved"


class ProposalNotRunnableError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "Applying this suggestion no longer describes a runnable workflow, because the workflow "
        "changed around it. Ask for a fresh suggestion."
    )
    default_code = "proposal_not_runnable"

    def __init__(self, reasons: list[str] | None = None) -> None:
        detail = self.default_detail
        if reasons:
            detail = f"{detail} {' '.join(reasons)}"
        super().__init__(detail)


class WorkflowNotLiveError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Suggestions need a live workflow. Enable it first."
    default_code = "workflow_not_live"


class WorkflowHasNoEmailStepError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "Self-driving only works on workflows that send email for now. "
        "Add an email step and publish the workflow to turn it on."
    )
    default_code = "workflow_has_no_email_step"


class WorkflowNotOptimisedError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This workflow is not set up for suggestions. Turn on 'Suggest improvements' on the workflow "
        "before proposing a change to it."
    )
    default_code = "workflow_not_optimized"


class ProposalOutOfDateError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "Someone changed this workflow where the suggestion changes it, so approving it would undo "
        "their edit. Reject it, and the scout can suggest again from the current version on its next run."
    )
    default_code = "proposal_out_of_date"

    def __init__(self, conflicts: list[str] | None = None) -> None:
        detail = self.default_detail
        if conflicts:
            detail = f"{detail} It changes: {', '.join(conflicts)}."
        super().__init__(detail)


def _validate_merge_keys(field: str, items: Any) -> None:
    """Merging is keyed on `id`, so a missing or repeated one has no defined meaning. Reject it here
    rather than picking a winner and staging a draft the author did not write."""
    if not isinstance(items, list):
        return
    seen: set[str] = set()
    for index, item in enumerate(items):
        key = item_id(item)
        if not isinstance(key, str) or not key:
            raise exceptions.ValidationError(
                f"`{field}[{index}]` needs the `id` of the step it changes. Send only the steps you change."
            )
        if key in seen:
            raise exceptions.ValidationError(f"`{field}` names `{key}` twice.")
        seen.add(key)


class HogFlowPagination(FacadeLimitOffsetPagination):
    default_limit = 100
    max_limit = 500


@frozen
class _DeletedWorkflow:
    """What a usage event names about a workflow that a bulk delete removed."""

    id: uuid_mod.UUID
    name: str | None


class SentBroadcastLockedError(exceptions.ValidationError):
    default_detail = (
        "This broadcast already started sending, so it can't be edited or sent again. Send it again as a new broadcast "
        "instead."
    )
    default_code = "broadcast_locked"


class StaleWorkflowUpdateError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This workflow was updated elsewhere since you loaded it. Reload to get the latest version before saving."
    )
    default_code = "stale_update"


class DraftExistsError(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This workflow has an open draft. Publish or discard it first, or pass overwrite=true to "
        "replace it with the restored revision."
    )
    default_code = "draft_exists"


# The confirm token makes the publish preview structurally unskippable: only the preview mints it,
# and it signs the exact draft it previewed — so a valid token proves the caller saw the impact
# summary for the draft being published. Short max-age keeps the previewed counts fresh.
PUBLISH_CONFIRM_TOKEN_MAX_AGE = timedelta(minutes=15)
IN_FLIGHT_CACHE_SECONDS = 30
_PUBLISH_CONFIRM_SALT = "hogflow-publish"


def mint_publish_confirm_token(hog_flow: WorkflowEditState) -> str:
    return TimestampSigner(salt=_PUBLISH_CONFIRM_SALT).sign(
        publish_confirm_value(hog_flow_id=hog_flow.id, draft_updated_at=hog_flow.draft_updated_at)
    )


# Same structural-unskippability pattern for batch dispatch: only the blast-radius preview mints
# this token, and it signs the exact audience filters it sized - so a valid token proves the
# caller saw the recipient count for the filters being dispatched. Short max-age keeps it fresh.
AUDIENCE_CONFIRM_TOKEN_MAX_AGE = timedelta(minutes=15)
_AUDIENCE_CONFIRM_SALT = "hogflow-batch-audience"


def _audience_confirm_value(
    team_id: int, filters: dict, group_type_index: Optional[int] = None, dedupe_key: Optional[str] = None
) -> str:
    # group_type_index and dedupe_key change the previewed count, so they're part of what the
    # caller confirmed. Dispatch always runs person-scope without a caller-chosen dedupe, so
    # tokens minted under other semantics must not authorize it.
    canonical = json.dumps(filters, sort_keys=True, separators=(",", ":"))
    return f"{team_id}:{group_type_index}:{dedupe_key}:{hashlib.sha256(canonical.encode()).hexdigest()[:32]}"


def mint_audience_confirm_token(
    team_id: int, filters: dict, group_type_index: Optional[int] = None, dedupe_key: Optional[str] = None
) -> str:
    return TimestampSigner(salt=_AUDIENCE_CONFIRM_SALT).sign(
        _audience_confirm_value(team_id, filters, group_type_index, dedupe_key)
    )


WRITABLE_DRAFT_CONTENT_FIELDS = frozenset(DRAFT_CONTENT_FIELDS) - frozenset(HogFlowSerializer.Meta.read_only_fields)


class HogFlowVersionMetricsRequestSerializer(AppMetricsRequestSerializer):
    """The versioned metrics request: the shared parameters plus the version to read."""

    version = serializers.IntegerField(
        required=True,
        help_text=(
            "Read one workflow version's series: every run of that version, keyed on the workflow. "
            "The unversioned read keys batch and broadcast runs on the run instead, so it is not the "
            "sum of the versions; compare versions with each other, not with it."
        ),
    )


# Broadcasts are hog flows too, so these operations also show on the broadcasts API docs page.
_BROADCAST_DOCS = {"x-product": "workflows", "x-swagger-tag": ["workflows", "broadcasts"]}


@extend_schema(extensions={"x-product": "workflows", "x-swagger-tag": "workflows"})
@extend_schema_view(
    metrics=extend_schema(
        parameters=[AppMetricsRequestSerializer], responses=AppMetricResponseSerializer, extensions=_BROADCAST_DOCS
    ),
    create=extend_schema(extensions=_BROADCAST_DOCS),
    retrieve=extend_schema(extensions=_BROADCAST_DOCS),
    update=extend_schema(extensions=_BROADCAST_DOCS),
    partial_update=extend_schema(extensions=_BROADCAST_DOCS),
    destroy=extend_schema(extensions=_BROADCAST_DOCS),
    metrics_totals=extend_schema(
        parameters=[AppMetricsRequestSerializer], responses=AppMetricsTotalsResponseSerializer
    ),
    list=extend_schema(
        parameters=[
            OpenApiParameter("id", OpenApiTypes.UUID),
            OpenApiParameter("created_at", OpenApiTypes.DATETIME),
            OpenApiParameter("updated_at", OpenApiTypes.DATETIME),
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                enum=sorted(HogFlowState.values),
                description="\n".join(f"* `{value}` - {label}" for value, label in HogFlowState.choices),
            ),
            OpenApiParameter(
                "optimization_enabled",
                OpenApiTypes.BOOL,
                description="Only workflows someone turned suggestions on for.",
            ),
            OpenApiParameter(
                "name",
                OpenApiTypes.STR,
                description="Only workflows whose name contains this text, ignoring case. Unlike `search`, it never reads descriptions, tags or step content.",
            ),
            OpenApiParameter(
                "search",
                OpenApiTypes.STR,
                description="Case-insensitive search. Matches workflow name, description and tag names first; only when nothing matches those, it matches step names and the subject line, preheader and body text of email steps, in both the live workflow and its pending draft.",
            ),
            OpenApiParameter(
                "created_by",
                OpenApiTypes.UUID,
                description="Filter to workflows created by the user with this uuid.",
            ),
            OpenApiParameter(
                "tags",
                OpenApiTypes.STR,
                description='JSON-encoded list of tag names, e.g. ["growth", "onboarding"]. Returns workflows that carry at least one of these tags.',
            ),
            OpenApiParameter(
                "type",
                OpenApiTypes.STR,
                description="Comma-separated workflow types. `loop` and `broadcast` return the workflows those surfaces own; `messaging` returns the remaining workflows with an email, SMS, or push action, and `automation` the rest.",
            ),
            OpenApiParameter(
                "origin_product",
                OpenApiTypes.STR,
                enum=LISTED_ORIGIN_PRODUCTS,
                description="Filter to workflows owned by a product surface, e.g. `loops` for Desktop loops.",
            ),
            OpenApiParameter(
                "source_record",
                OpenApiTypes.STR,
                description="Filter to workflows started from this record, as '<kind>:<id>', e.g. `early_access:<id>`.",
            ),
            OpenApiParameter(
                "trigger",
                OpenApiTypes.STR,
                description='Filter by trigger config as a JSON object. Returns workflows whose trigger contains the given object, e.g. {"type": "event"}.',
            ),
            OpenApiParameter(
                "broadcast_eligible",
                OpenApiTypes.BOOL,
                description="Pass `true` to return broadcasts plus the ordinary workflows the broadcasts UI can render: a batch trigger and a single email step.",
            ),
            OpenApiParameter(
                "broadcast_status",
                OpenApiTypes.STR,
                description=(
                    "Comma-separated broadcast statuses as the broadcasts UI shows them: draft, scheduled, sending, "
                    "sent, partially_sent, failed, archived. Scheduled, sending, sent, partially_sent and failed "
                    "come from the latest run and whether a schedule still has sends to come. A latest run that is "
                    "completed reads as sent, partially_failed as partially_sent, and failed or cancelled as failed. "
                    "With a schedule still to come, a completed or partially_failed latest run reads as scheduled."
                ),
            ),
            OpenApiParameter(
                "latest_send_first",
                OpenApiTypes.BOOL,
                description="Pass `true` to order by when each workflow's newest completed or partially_failed run finished, newest first. Workflows that never finished such a run come last.",
            ),
        ],
        extensions=_BROADCAST_DOCS,
    ),
    # The mixin action's default schema documents integer ids; workflows are keyed by UUID.
    bulk_update_tags=extend_schema(
        request=BulkUpdateTagsUUIDRequestSerializer,
        responses={200: BulkUpdateTagsUUIDResponseSerializer},
    ),
)
class HogFlowViewSet(
    TaggedItemViewSetMixin,
    TeamAndOrgViewSetMixin,
    AccessControlViewSetMixin,
    LogEntryMixin,
    AppMetricsMixin,
    viewsets.ModelViewSet,
):
    permission_classes = [CDPPropertyAccessPermission]

    scope_object = "hog_flow"
    request_dependent_scope_actions = frozenset({"user_blast_radius"})
    scope_object_read_actions = [
        "list",
        "retrieve",
        "logs",
        "metrics",
        "metrics_version",
        "metrics_totals",
        "metrics_global",
        "team_reputation",
        "email_sending_suspension",
        "broadcast_conversion_candidates",
        "user_blast_radius",
        "assets",
        "asset_content",
        "revisions",
        "revision_detail",
        "proposal_detail",
        "proposal_outcome",
        "in_flight",
        "send_calendar",
    ]
    scope_object_write_actions = [
        "create",
        "update",
        "partial_update",
        "destroy",
        "invocations",
        "schedule_detail",
        "run",
        "bulk_delete",
        "rerun",
        "cancel_invocations",
        "cancel_batch_job",
        "graph",
        "action_email",
        "publish",
        "discard_draft",
        "restore_revision",
        "resume_email_sending",
        "convert_to_broadcast",
        "approve_proposal",
        "reject_proposal",
        "bulk_update_tags",
        "apply_utm_defaults",
    ]
    queryset = HogFlow.objects.all()
    bulk_update_tags_request_serializer_class = BulkUpdateTagsUUIDRequestSerializer
    bulk_tag_activity_scope = "HogFlow"
    pagination_class = HogFlowPagination
    log_source = "hog_flow"
    app_source = "hog_flow"
    function_kind = "hog_flow"
    _workflow_last_runs: dict[uuid_mod.UUID, WorkflowLastRunDTO] | None = None
    # WorkflowProposalSerializer reads the workflow to tell whether each proposal is stale.
    _proposals_hog_flow: WorkflowEditState | None = None

    @extend_schema(parameters=[HogFlowVersionMetricsRequestSerializer], responses=AppMetricResponseSerializer)
    @action(detail=True, methods=["GET"], url_path="metrics/version")
    def metrics_version(self, request: Request, *args, **kwargs):
        """One published version's series. Every hog flow metric is mirrored under
        `hog_flow_version` with the version appended to the id, which is what makes "before and
        after this change" answerable at all. The unversioned read keys batch and broadcast runs on
        the run instead, so it is not the sum of the versions."""
        hog_flow = self._workflow_ref()
        param_serializer = HogFlowVersionMetricsRequestSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)

        after_date, _, _ = relative_date_parse_with_delta_mapping(params.get("after", "-7d"), self.team.timezone_info)
        before_date, _, _ = relative_date_parse_with_delta_mapping(params.get("before", "-0d"), self.team.timezone_info)

        data = fetch_app_metrics_trends(
            team_id=self.team_id,
            app_source=HOG_FLOW_VERSION_APP_SOURCE,
            app_source_id=f"{hog_flow.id}/{params['version']}",
            instance_id=params.get("instance_id"),
            interval=params.get("interval", "day"),
            after=after_date,
            before=before_date,
            breakdown_by=params.get("breakdown_by"),
            name=params.get("name") or None,
            kind=params.get("kind") or None,
        )
        return Response(AppMetricResponseSerializer(instance=data).data)

    def dangerously_get_required_scopes(self, request, view) -> Optional[list[str]]:
        # Dual-method custom actions need method-aware scopes — the action-name-based read/write
        # lists above can't distinguish GET (read) from POST (write) on the same action. Without
        # this, these actions declare no scope and reject all personal-API-key (MCP) access.
        if self.action == "optimization":
            # Reading the opt-in is workflow-read; flipping it decides whether an agent may read the workflow, so it is a write.
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return ["hog_flow:read"]
            return ["hog_flow:write"]
        if self.action == "proposals":
            # Listing is workflow-read. Authoring takes its own narrow scope, so a producer can suggest without
            # being able to publish.
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return ["hog_flow:read"]
            return ["hog_flow_proposal:write"]
        if self.action in ("batch_jobs", "schedules"):
            # Dispatching (or scheduling) fans out to persons and renders person properties into
            # outbound messages, so it's person-data access on top of the workflow write.
            # Listing jobs/schedules stays workflow-read.
            if request.method in ("GET", "HEAD", "OPTIONS"):
                return ["hog_flow:read"]
            return ["hog_flow:write", "person:read"]
        # Sizing an audience reads person or group data through caller-supplied filters, so the scopes depend
        # on the request. The web builder uses session auth, so live sizing while editing is unaffected.
        if self.action == "user_blast_radius":
            # A body that fails validation gets the strictest scopes, and the handler then rejects it.
            serializer = BlastRadiusRequestSerializer(data=request.data)
            if not serializer.is_valid():
                return ["hog_flow:read", "person:read", "group:read", "query:read"]
            params = serializer.validated_data
            return [
                "hog_flow:read",
                *audience_sizing_data_scopes(params["filters"], is_group=params.get("group_type_index") is not None),
            ]
        # Invocation inspection returns distinct_id / person_id and the raw triggering payload
        # (invocation_globals: event/person/groups), so it's person-data access — require person:read
        # on top of workflow read. A hog_flow:read-only token must not be
        # able to enumerate who a workflow ran for. The count endpoint returns no person data but
        # accepts a distinct_id filter, so without person:read it would be a person-existence oracle.
        if self.action in ("invocation_results", "invocation_result", "invocation_results_count"):
            return ["hog_flow:read", "person:read"]
        # Assets expose recipient/distinct_id/person_id and the message bytes — require
        # person:read so a hog_flow:read-only token can't enumerate who got emailed.
        if self.action in ("assets", "asset_content"):
            return ["hog_flow:read", "person:read"]
        # A test invocation resolves the event's $groups into real group properties server-side, so a
        # hog_flow:write-only token could branch on group_0.properties and read the returned logs/variables
        # as a group-property oracle. Require group:read on top. The web builder uses session auth, so
        # running tests while editing is unaffected.
        if self.action == "invocations":
            scopes = ["hog_flow:write", "group:read"]
            if self._test_invocation_may_read_cohort_membership(request):
                scopes.append("person:read")
            return scopes
        # Rerun re-executes stored invocations — it replays up to 30 days of
        # persisted event/person/group data through the current (possibly
        # reconfigured) workflow. A `hog_flow:write`-only token could use that to
        # route historical data it can't otherwise read to a destination it
        # controls, so gate rerun on person:read + group:read on top of write —
        # the same data-read scopes invocation inspection requires. (`hog_flow:read`
        # would be a no-op since :write already satisfies it.)
        if self.action == "rerun":
            return ["hog_flow:write", "person:read", "group:read"]
        return None

    _cohort_conditions_rollout: Optional[bool] = None

    def _test_invocation_may_read_cohort_membership(self, request: Request) -> bool:
        workflow_id = self.kwargs.get("pk")
        if workflow_id is None:
            return False
        if self._cohort_conditions_rollout is None:
            user = getattr(request, "user", None)
            self._cohort_conditions_rollout = (
                user is not None
                and not user.is_anonymous
                and not isinstance(user, SyntheticUser)
                and cohort_conditions_rolled_out(user, str(self.team.organization_id))
            )
        if self._cohort_conditions_rollout:
            return True
        data = request.data if isinstance(request.data, dict) else {}
        configuration = data.get("configuration")
        if _actions_reference_cohorts(configuration.get("actions") if isinstance(configuration, dict) else None):
            return True
        try:
            hog_flow = get_workflow_edit_state(
                team_id=self.team_id, workflow_id=workflow_id, user_access_control=None, required_level=None
            )
        except WorkflowNotFound:
            return False
        draft_actions = hog_flow.draft.get("actions") if isinstance(hog_flow.draft, dict) else None
        return _actions_reference_cohorts(hog_flow.actions) or _actions_reference_cohorts(draft_actions)

    def get_serializer_class(self) -> type[BaseSerializer]:
        if self.action == "list":
            # MCP list ("workflows-list") is a discovery/summary tool — return metadata only so it
            # never exposes action config bodies (which can hold credential-like values). The web app
            # and raw API keep the full graph, which they legitimately need (e.g. client-side
            # duplication); MCP callers drill into a single workflow via retrieve instead.
            if self.request is not None and self._is_mcp_request(self.request):
                return HogFlowSummarySerializer
            return HogFlowMinimalSerializer
        if self.action in ("update", "partial_update"):
            return HogFlowUpdateSerializer
        return HogFlowSerializer

    def get_serializer_context(self) -> dict:
        # Drives draft strictness in the serializers: web-builder drafts stay lenient, programmatic
        # (MCP/API) drafts validate fully. Set here so the decision is tied to the request entry point,
        # not inferred deep in the serializer (which would also catch internal re-saves like the refresh
        # command). See _should_validate_strictly.
        context = super().get_serializer_context()
        context["event_source"] = get_event_source(self.request)
        context["default_new_email_steps_to_sandbox"] = self.action in WORKFLOW_SAVE_ACTIONS
        if self._workflow_last_runs is not None:
            context["workflow_last_runs"] = self._workflow_last_runs
        if self._proposals_hog_flow is not None:
            context["hog_flow"] = self._proposals_hog_flow
        return context

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        trigger = self._trigger_filter()
        if trigger:
            queryset = queryset.filter(trigger__contains=trigger)
        return queryset

    def _trigger_filter(self) -> Any:
        if not self.request.GET.get("trigger"):
            return None
        try:
            return json.loads(self.request.GET["trigger"])
        except (ValueError, KeyError, TypeError):
            raise exceptions.ValidationError({"trigger": f"Invalid trigger"})

    def _tags_filter(self) -> frozenset[str]:
        raw = self.request.GET.get("tags")
        if not raw:
            return frozenset()
        try:
            tags = json.loads(raw)
        except ValueError:
            raise exceptions.ValidationError({"tags": "Must be a JSON-encoded list of tag names"})
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise exceptions.ValidationError({"tags": "Must be a JSON-encoded list of tag names"})
        return frozenset(tags)

    def _list_query(self) -> WorkflowListQuery:
        """The list's query parameters, validated in the order the list has always checked them."""
        params = self.request.GET

        created_by_uuid: uuid_mod.UUID | None = None
        created_by = params.get("created_by")
        if created_by:
            try:
                created_by_uuid = uuid_mod.UUID(created_by)
            except ValueError:
                raise exceptions.ValidationError({"created_by": "Must be a valid user uuid"})

        types: set[str] = set()
        workflow_type = params.get("type")
        if workflow_type:
            types = {value for value in workflow_type.split(",") if value}
            unknown = sorted(types - set(WORKFLOW_TYPES))
            # A value of only separators names no type. Filtering on nothing would answer with an
            # empty list, so it is rejected the way any other unusable value is.
            if unknown or not types:
                named = f"Unknown: {', '.join(unknown)}. " if unknown else ""
                raise exceptions.ValidationError({"type": f"{named}Must be one of: {', '.join(WORKFLOW_TYPES)}"})

        broadcast_statuses: set[str] = set()
        broadcast_status = params.get("broadcast_status")
        if broadcast_status:
            broadcast_statuses = {value for value in broadcast_status.split(",") if value}
            unknown_statuses = sorted(broadcast_statuses - set(BROADCAST_STATUSES))
            if unknown_statuses or not broadcast_statuses:
                raise exceptions.ValidationError(
                    {"broadcast_status": f"Must be one or more of: {', '.join(BROADCAST_STATUSES)}"}
                )

        origin_product = params.get("origin_product")
        if origin_product and origin_product not in LISTED_ORIGIN_PRODUCTS:
            raise exceptions.ValidationError({"origin_product": f"Must be one of: {', '.join(LISTED_ORIGIN_PRODUCTS)}"})

        trigger = self._trigger_filter()
        tags = self._tags_filter()

        search = (params.get("search") or "").strip()
        if len(search) > 200:
            raise exceptions.ValidationError({"search": "Search term cannot exceed 200 characters"})

        return WorkflowListQuery(
            search=search,
            created_by_uuid=created_by_uuid,
            types=frozenset(types),
            origin_product=origin_product or None,
            trigger=trigger,
            broadcast_eligible=params.get("broadcast_eligible") == "true",
            broadcast_statuses=frozenset(broadcast_statuses),
            suggestions_first=params.get("suggestions_first") in ("true", "1"),
            tags=tags,
            latest_send_first=params.get("latest_send_first") == "true",
            field_filters={name: params[name] for name in WORKFLOW_FIELD_FILTER_PARAMS if name in params},
        )

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        query = self._list_query()

        def fetch(page_request: PageRequest) -> Page[Workflow]:
            try:
                page = list_workflows(
                    team_id=self.team_id,
                    query=query,
                    # Service credentials are synthetic users that UserAccessControl cannot evaluate.
                    user_access_control=None if is_service_auth(request) else self.user_access_control,
                    # Half implemented: admins may want to list workflows they cannot open.
                    include_all_if_admin=request.GET.get("admin_include_all") == "true",
                    page=page_request,
                )
            except WorkflowListFiltersInvalid as invalid:
                raise exceptions.ValidationError(
                    {
                        name: [exceptions.ErrorDetail(error.message, code=error.code) for error in errors]
                        for name, errors in invalid.errors.items()
                    }
                )

            # The MCP summary serializer has no last_run, so only the full list row pays for the lookup.
            if self.get_serializer_class() is HogFlowMinimalSerializer:
                # One lookup for every loop on the page, so each row does not query tasks on its own.
                loop_ids = [flow.id for flow in page.results if flow.origin_product == HogFlowOriginProduct.LOOPS]
                self._workflow_last_runs = list_workflow_last_runs(self.team_id, request.user.id, loop_ids)
            return page

        return facade_page_response(self, fetch)

    @validated_request(
        query_serializer=SendCalendarQuerySerializer,
        responses={200: OpenApiResponse(response=SendCalendarFlowSerializer(many=True))},
        summary="List the scheduled sends for the send calendar",
        description=(
            "Active batch and schedule workflows with an email step that is not transactional, and that have "
            "a schedule with sends to come or a batch run inside the range. Each carries only the fields a "
            "calendar card shows. Read a single workflow for its full configuration."
        ),
    )
    @action(detail=False, methods=["GET"], url_path="send_calendar", pagination_class=None, filter_backends=[])
    def send_calendar(self, request: ValidatedRequest, *args: Any, **kwargs: Any) -> Response:
        flows = list_send_calendar_flows(
            team_id=self.team_id,
            start=request.validated_query_data["start"],
            end=request.validated_query_data["end"],
            workflow_ids=request.validated_query_data.get("ids"),
            # Service credentials are synthetic users that UserAccessControl cannot evaluate.
            user_access_control=None if is_service_auth(request) else self.user_access_control,
        )
        return Response(SendCalendarFlowSerializer(flows, many=True).data)

    def safely_get_object(self, queryset):
        # TODO(team-workflows): Somehow implement version lookups
        return super().safely_get_object(queryset)

    def _object_access(self) -> tuple[UserAccessControl | None, str | None]:
        """The access control and level that `AccessControlPermission.has_object_permission` would check."""
        # Service credentials are synthetic users that UserAccessControl cannot evaluate.
        if is_service_auth(self.request):
            return None, None
        return self.user_access_control, AccessControlPermission()._get_required_access_level(self.request, self)

    def _workflow(self) -> Workflow:
        """The workflow in the URL, or 404 when the team has none with that id, or 403 below the required level."""
        return self._checked_lookup(get_workflow)

    def _workflow_ref(self) -> WorkflowRef:
        """The same lookup and access check as _workflow, for an action that only needs the workflow's identity."""
        return self._checked_lookup(get_workflow_ref)

    def _edit_state(self) -> WorkflowEditState:
        """The same lookup and access check as _workflow, for an edit the serializer validates."""
        return self._checked_lookup(get_workflow_edit_state)

    def _written_workflow(self, result: WorkflowWriteResult) -> Workflow:
        """The workflow a write left behind, for the response, events and activity log."""
        user_access_control = None if is_service_auth(self.request) else self.user_access_control
        return workflow_from_fields(fields=result.current, user_access_control=user_access_control)

    def _checked_lookup(self, lookup: Callable[..., _LookupResult]) -> _LookupResult:
        user_access_control, required_level = self._object_access()
        try:
            return lookup(
                team_id=self.team_id,
                workflow_id=self.kwargs["pk"],
                user_access_control=user_access_control,
                required_level=required_level,
            )
        except WorkflowNotFound:
            raise exceptions.NotFound()
        except WorkflowAccessDenied as denied:
            raise exceptions.PermissionDenied(f"You do not have {denied.required_level} access to this resource.")

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        return Response(self.get_serializer(self._workflow()).data)

    @staticmethod
    def _is_mcp_request(request: Request) -> bool:
        return request.headers.get("x-posthog-client") == "mcp"

    @extend_schema(
        request=HogInvocationRerunRequestSerializer,
        responses={200: HogInvocationRerunResponseSerializer, 400: HogInvocationRerunResponseSerializer},
    )
    @action(detail=True, methods=["POST"])
    def rerun(self, request: Request, *args, **kwargs) -> Response:
        """
        Rerun past invocations of this hog flow from their stored payloads.

        Same shape and semantics as the hog function rerun endpoint —
        proxies through to the CDP worker, which reads matching rows from
        ClickHouse, rehydrates from `invocation_globals`, and re-enqueues
        onto cyclotron with `is_retry=1`.

        Because rerun replays historical event/person/group data, it requires
        `person:read` and `group:read` on top of `hog_flow:write`.
        """
        hog_flow = self._workflow_ref()
        serializer = HogInvocationRerunRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self._require_replay_vision_caller_access(request, self._edit_state().actions)

        # `serializer.data` runs `to_representation`, which converts the
        # `DateTimeField`s on `filter.window_start` / `filter.window_end` to
        # ISO-8601 strings — `requests.post(json=...)` can't serialize raw
        # `datetime` objects, so passing `validated_data` would 500 every
        # filter-mode rerun before the request even left Django.
        res = rerun_hog_invocations(
            team_id=self.team_id,
            function_kind="hog_flow",
            function_id=str(hog_flow.id),
            payload={**serializer.data, "replay_code_sends": True},
        )

        if res.status_code != 200:
            return Response(
                {"queued_count": 0, "skipped_count": 0, "detail": res.text},
                status=res.status_code,
            )

        return Response(res.json())

    @extend_schema(
        request=HogInvocationCancelRequestSerializer,
        responses={200: HogInvocationCancelResponseSerializer},
    )
    @action(detail=True, methods=["POST"], url_path="invocations/cancel")
    def cancel_invocations(self, request: Request, *args, **kwargs) -> Response:
        """
        Cancel in-flight invocations of this workflow, by id or all at once.

        Cancellation is asynchronous: runs are flagged here, then terminated by
        the workflow workers, promptly for parked runs (delays and waits) and at
        the next step boundary for runs mid-execution. Steps that already
        executed are not undone. Canceled runs can be re-run later via `rerun`.
        """
        # Workflow deletes are hard deletes, so a flow deleted with runs still parked has no row
        # here while its jobs live on. Cancel must still reach those jobs: fall back to the URL id,
        # which is safe because the service JWT pins team + flow and the sweep filters on both, so
        # an id that never belonged to this team matches nothing.
        try:
            hog_flow = self._workflow_ref()
            hog_flow_id = str(hog_flow.id)
        except exceptions.NotFound:
            hog_flow = None
            # The row is gone, so get_object's per-object access check never ran. Require
            # project-wide workflow editor access instead - without this, a member whose editor
            # access came from per-object grants could cancel any deleted flow's runs by UUID.
            if not authorization.check(
                resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.EDIT
            ):
                raise exceptions.NotFound()
            try:
                hog_flow_id = str(uuid_mod.UUID(self.kwargs["pk"]))
            except (ValueError, KeyError):
                raise exceptions.NotFound()

        serializer = HogInvocationCancelRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        invocation_ids = serializer.validated_data.get("invocation_ids")
        payload: dict = (
            {"invocation_ids": [str(i) for i in invocation_ids]} if invocation_ids is not None else {"all": True}
        )

        # One CDP call flags a bounded chunk of rows, so a very large workflow needs several.
        # Two stopping conditions keep one request from pinning a worker on a pathological
        # backlog: a cap on the number of calls, and a wall-clock budget so that a
        # slow-but-responsive CDP cannot stack several near-timeout (30s each) calls into a
        # multi-minute hold. Either way the response's `done: false` tells the caller to
        # request again for the rest.
        sweep_deadline = monotonic() + 20
        data: dict = {"marked": 0, "remaining": 0, "done": False}
        for _ in range(5):
            res = cancel_hog_flow_invocations(team_id=self.team_id, hog_flow_id=hog_flow_id, payload=payload)
            if res.status_code != 200:
                raise exceptions.APIException(detail=res.text, code="cancel_failed")
            page = res.json()
            data = {
                "marked": data["marked"] + page.get("marked", 0),
                "remaining": page.get("remaining", 0),
                "done": page.get("done", False),
            }
            if data["done"] or monotonic() >= sweep_deadline:
                break

        if hog_flow is not None:
            self._report_workflow_action(
                "hog_flow_invocations_cancel_requested",
                hog_flow,
                {"mode": "ids" if invocation_ids is not None else "all", "marked": data["marked"]},
            )
        return Response(data)

    def _emit_resource_edited(self, instance: Workflow) -> None:
        # Realtime "edited elsewhere" signal so an open builder (or another tab) can refresh instead of
        # clobbering edits made via a different channel (UI/MCP/API). Fires for every channel; the
        # frontend dedupes its own echo by comparing updated_at. Transient — no inbox notification.
        self._publish_resource_edited(instance.id, instance.updated_at, instance.draft_updated_at)

    def _publish_resource_edited(
        self, workflow_id: uuid_mod.UUID, updated_at: datetime, draft_updated_at: Optional[datetime]
    ) -> None:
        publish_resource_edited(
            team=self.team,
            resource_type="HogFlow",
            resource_id=str(workflow_id),
            updated_at=_edited_at(updated_at, draft_updated_at),
            actor_user_id=getattr(self.request.user, "id", None),
            ac_resource_type=self.scope_object,
        )

    def _report_workflow_action(
        self,
        event: str,
        instance: "Workflow | WorkflowRef | WorkflowEditState | _DeletedWorkflow",
        extra_properties: Optional[dict] = None,
    ) -> None:
        # report_user_action injects source and MCP-client properties from the request, so usage is
        # attributable per channel (web builder vs MCP vs raw API). Capture must never break the request.
        try:
            report_user_action(
                self.request.user,
                event,
                {
                    "workflow_id": str(instance.id),
                    "workflow_name": instance.name,
                    # A WorkflowRef or a deleted workflow carries no origin.
                    "origin_product": getattr(instance, "origin_product", None),
                    "team_id": str(self.team_id),
                    "organization_id": str(self.organization.id),
                    **_classification_properties(event, instance),
                    **({"ab_tests_enabled": ab_tests_enabled(self.team)} if event in PUBLISHED_WORKFLOW_EVENTS else {}),
                    **(extra_properties or {}),
                },
                team=self.team,
                request=self.request,
            )
        except Exception as e:
            logger.warning("Failed to capture workflow usage event", workflow_event=event, error=str(e))

    def perform_create(self, serializer):
        if self._is_mcp_request(self.request) and serializer.validated_data.get("status") == HogFlowState.ACTIVE:
            raise exceptions.ValidationError(
                "You can't one-shot active workflows via MCP. "
                "Create as draft, test with workflows-test-run, then enable with workflows-enable."
            )

        result = create_workflow(
            team_id=self.team_id,
            user_id=self._actor_id(),
            validated_data=serializer.validated_data,
            before_write=lambda: self._set_up_sandbox_sender_for_save(serializer),
        )
        serializer.instance = self._written_workflow(result)
        if not serializer.context.get(SANDBOX_SENDER_SET_UP_IN_WRITE):
            self._set_up_sandbox_sender_after_commit(serializer)
        self._log_activity(serializer.instance.id, serializer.instance.name, "created", detail_type="standard")
        self._emit_resource_edited(serializer.instance)

        self._report_workflow_action(
            "hog_flow_created",
            serializer.instance,
            {
                "edges_count": len(serializer.instance.edges or []),
                "actions_count": len(serializer.instance.actions or []),
                "entry_attempt_id": _entry_attempt_id(result),
            },
        )

    def perform_update(self, serializer):
        # Guardrails for MCP/LLM callers (gated on x-posthog-client: mcp; the frontend and raw API are
        # unaffected). We check the raw request payload, not serializer.validated_data — HogFlowSerializer.validate
        # injects derived fields like 'trigger' and 'billable_action_types' which would otherwise make every
        # status-only PATCH look like a mixed edit.
        route_to_draft = False
        if self._is_mcp_request(self.request):
            keys = set(self.request.data.keys())
            has_status = "status" in keys
            has_non_status = bool(keys - {"status"})

            # Status transitions must go through the dedicated lifecycle tools (status-only PATCHes); a mixed
            # status + field payload is rejected so MCP can't sneak a transition through a field update.
            if has_status and has_non_status:
                raise exceptions.ValidationError(
                    "Status changes via MCP must use workflows-enable / workflows-disable / "
                    "workflows-archive — they can't be combined with other field updates."
                )

            # Whole-graph replacement through a plain update wipes any step the payload omits - a
            # partial actions list has destroyed live graphs. MCP edits the graph exclusively through
            # the id-addressed patch endpoint; the web builder keeps full-save semantics.
            if keys & {"actions", "edges"}:
                raise exceptions.ValidationError(
                    "actions/edges can't be replaced via workflows-update - a partial list silently "
                    "drops every step it omits. Edit the graph with workflows-patch-graph instead; it "
                    "changes steps by id and leaves the rest of the graph untouched."
                )

            # Content edits on active workflows, and workflows disabled from active, stage a draft.
            # Status-only lifecycle PATCHes and metadata-only edits apply straight to the live row.
            if (
                serializer.instance.status == HogFlowState.ACTIVE or serializer.instance.disabled_from_active
            ) and has_non_status:
                route_to_draft = bool(keys & set(DRAFT_CONTENT_FIELDS))
        elif serializer.instance.status == HogFlowState.ACTIVE and self.request.data.get("stage_draft"):
            # The web builder opts into the same draft routing per request ("stage_draft" rides the
            # raw body like "base_updated_at"). Callers that don't send it keep deploy-on-save, so
            # existing raw-API automation is unaffected.
            route_to_draft = bool(set(self.request.data.keys()) & set(DRAFT_CONTENT_FIELDS))

        try:
            result = update_workflow(
                team_id=self.team_id,
                user_id=self._actor_id(),
                hog_flow_id=serializer.instance.id,
                validated_data=serializer.validated_data,
                route_to_draft=route_to_draft,
                base_updated_at=self.request.data.get("base_updated_at"),
                base_live_updated_at=self.request.data.get("base_live_updated_at"),
                # Raw body like "base_updated_at": the web builder says whether it warned about the test sender.
                sandbox_sender_warned=self._sandbox_sender_warned(),
                includes_staged_draft=bool(self.request.data.get("includes_staged_draft"))
                and WRITABLE_DRAFT_CONTENT_FIELDS <= self.request.data.keys(),
                validated_status=serializer.instance.status,
                validated_disabled_from_active=serializer.instance.disabled_from_active,
                requested_exit_condition=serializer.initial_data.get("exit_condition"),
                before_write=lambda: self._set_up_sandbox_sender_for_save(serializer),
            )
        except WorkflowStale:
            raise StaleWorkflowUpdateError()
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        serializer.instance = self._written_workflow(result)
        self._report_schedules_paused(result, serializer.instance)
        self._log_activity(
            serializer.instance.id,
            serializer.instance.name,
            "updated",
            previous=result.previous,
            current=result.current,
        )
        self._emit_resource_edited(serializer.instance)

        # A workflow that kept suggestions on while it was off needs its scout back when it goes live again.
        if (
            result.previous.get("status") != HogFlowState.ACTIVE
            and serializer.instance.status == HogFlowState.ACTIVE
            and is_optimization_enabled(serializer.instance.id)
        ):
            self._sync_suggestions_scout(self.request)

        # PostHog capture for hog_flow activated (draft -> active)
        if result.previous.get("status") == HogFlowState.DRAFT and serializer.instance.status == HogFlowState.ACTIVE:
            self._report_workflow_action(
                "hog_flow_activated",
                serializer.instance,
                {
                    "edges_count": len(serializer.instance.edges or []),
                    "actions_count": len(serializer.instance.actions or []),
                    "entry_attempt_id": _entry_attempt_id(result),
                },
            )

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        partial = kwargs.pop("partial", False)
        state = self._edit_state()
        serializer = self.get_serializer(state, data=request.data, partial=partial)
        # Mirrors perform_update's routing: only the web builder's stage_draft sends steps to an active workflow's draft.
        serializer.context["email_base_is_draft"] = (
            state.status == HogFlowState.ACTIVE and bool(request.data.get("stage_draft")) and bool(state.draft)
        )
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        self.perform_destroy(self._workflow_ref())
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance: WorkflowRef) -> None:
        # Workflow deletes are hard deletes; without this override they leave no trail at all.
        # The audit row shares the delete's transaction so a failed delete rolls it back; the
        # usage event fires only after commit.
        with transaction.atomic():
            self._log_activity(instance.id, instance.name, "deleted")
            destroy_workflow(team_id=self.team_id, hog_flow_id=instance.id)
        self._report_workflow_action("hog_flow_deleted", instance, {"via": "destroy"})

    def _log_schedule_activity(
        self, hog_flow: WorkflowRef, *, before: Optional[WorkflowSchedule], after: Optional[WorkflowSchedule]
    ) -> None:
        log_workflow_schedule_activity(
            actor=self._activity_actor(), workflow_id=hog_flow.id, name=hog_flow.name, before=before, after=after
        )

    def _activity_actor(self) -> WorkflowActor:
        return WorkflowActor(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=cast(User, self.request.user),
            was_impersonated=is_impersonated(self.request),
        )

    def _log_activity(
        self,
        workflow_id: uuid_mod.UUID,
        name: Optional[str],
        activity: str,
        *,
        previous: Optional[Mapping[str, object]] = None,
        current: Optional[Mapping[str, object]] = None,
        detail_type: Optional[str] = None,
    ) -> None:
        log_workflow_activity(
            actor=self._activity_actor(),
            workflow_id=workflow_id,
            name=name,
            activity=activity,
            previous=previous,
            current=current,
            detail_type=detail_type,
        )

    def _actor_id(self) -> Optional[int]:
        return self.request.user.id if self.request.user.is_authenticated else None

    def _report_schedules_paused(self, result: WorkflowWriteResult, instance: Workflow) -> None:
        if result.schedules_paused:
            self._report_workflow_action(
                "hog_flow_schedules_paused_on_audience_change", instance, {"paused": result.schedules_paused}
            )

    def _validate_locked_content(
        self,
        state: WorkflowEditState,
        data: dict,
        enforce_graph_structure: bool = False,
        stages_draft: bool = False,
        prerendered_emails: Optional[dict[str, Any]] = None,
    ) -> dict:
        # Runs inside the write's row lock, against the locked row the service passes in.
        serializer = self.get_serializer(state, data=data, partial=True)
        serializer.context["email_base_is_draft"] = stages_draft and bool(state.draft)
        if prerendered_emails is not None:
            serializer.context["prerendered_emails"] = prerendered_emails
        if enforce_graph_structure:
            # The surgical endpoints are the paths where structural corruption would be newly introduced,
            # so they enforce graph validation as a hard error (unlike the lenient full-save path).
            serializer.context["enforce_graph_structure"] = True
        serializer.context["stages_draft"] = stages_draft
        serializer.is_valid(raise_exception=True)
        self._set_up_sandbox_sender_for_save(serializer)
        return serializer.validated_data

    def _stages_surgical_edit(self, state: WorkflowEditState) -> bool:
        # Mirrors the routing in edit_workflow_content, which stages these edits with stage_if_protected.
        return self._is_mcp_request(self.request) and (
            state.status == HogFlowState.ACTIVE or state.disabled_from_active is True
        )

    def _sandbox_sender_warned(self) -> Optional[bool]:
        # A form body sends "false" as a string, which an identity check against False would skip.
        value = self.request.data.get("sandbox_sender_warned")
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise exceptions.ValidationError({"sandbox_sender_warned": "Must be true or false."})

    def _set_up_sandbox_sender_for_save(self, serializer: serializers.BaseSerializer) -> None:
        step_ids = _test_sender_step_ids(cast(dict, serializer.validated_data).get("actions"))
        if step_ids and self._set_up_sandbox_sender_in_the_write(getattr(serializer.instance, "id", None), step_ids):
            serializer.context[SANDBOX_SENDER_SET_UP_IN_WRITE] = True
        elif serializer.instance is not None:
            self._set_up_sandbox_sender_after_commit(serializer)

    def _set_up_sandbox_sender_in_the_write(self, workflow_id: Any, step_ids: Sequence[str]) -> bool:
        user = self.request.user
        try:
            with transaction.atomic():
                if (
                    isinstance(user, User)
                    and not has_sandbox_sender(self.team.id)
                    and _can_set_up_sandbox_sender(self.team, user)
                ):
                    provision_sandbox_sender_if_available(self.team, user)
        except Exception:
            logger.warning(
                "sandbox_sender_setup_moved_after_commit",
                team_id=self.team.id,
                workflow_id=str(workflow_id) if workflow_id else None,
                action_ids=step_ids,
                exc_info=True,
            )
            return False
        return True

    def _set_up_sandbox_sender_after_commit(self, serializer: serializers.BaseSerializer) -> None:
        step_ids = _test_sender_step_ids(cast(dict, serializer.validated_data).get("actions"))
        if step_ids:
            workflow_id = getattr(serializer.instance, "id", None)
            transaction.on_commit(lambda: self._try_to_set_up_sandbox_sender("save", workflow_id, step_ids))

    def _try_to_set_up_sandbox_sender(self, path: str, workflow_id: Any, step_ids: Sequence[str]) -> None:
        user = self.request.user
        try:
            with transaction.atomic():
                if (
                    isinstance(user, User)
                    and not has_sandbox_sender(self.team.id)
                    and _can_set_up_sandbox_sender(self.team, user)
                ):
                    provision_sandbox_sender_if_available(self.team, user)
        except Exception as error:
            SANDBOX_SENDER_SETUP_FAILURES.labels(path=path).inc()
            logger.exception(
                "sandbox_sender_setup_failed",
                team_id=self.team.id,
                workflow_id=str(workflow_id) if workflow_id else None,
                action_ids=step_ids,
                path=path,
            )
            capture_exception(error)

    @extend_schema(request=HogFlowGraphUpdateSerializer, responses={200: HogFlowSerializer})
    @action(detail=True, methods=["PATCH"])
    def graph(self, request: Request, *args, **kwargs) -> Response:
        # Surgical graph editing: apply a small, id-addressed op list to the stored graph instead of
        # re-transmitting every action and edge. Reads, applies, validates, and saves atomically so a
        # rejected batch leaves the workflow untouched (and concurrent edits can't interleave).
        op_serializer = HogFlowGraphUpdateSerializer(data=request.data)
        op_serializer.is_valid(raise_exception=True)
        operations = op_serializer.validated_data["operations"]

        # Authorize + team-scope via the normal lookup; the service re-reads FOR UPDATE inside the transaction.
        workflow_ref = self._workflow_ref()

        # Email documents render in node processes, so they render here, against the unlocked row, the way the
        # locked section will base the edit; if the row moves before the lock, the apply conflicts.
        unlocked = self._edit_state()
        if self._stages_surgical_edit(unlocked) and unlocked.draft:
            unlocked_actions = list(unlocked.draft.get("actions") or [])
            unlocked_edges = list(unlocked.draft.get("edges") or [])
        else:
            unlocked_actions, unlocked_edges = list(unlocked.actions or []), list(unlocked.edges or [])
        prerendered = _prerender_email_documents(
            unlocked,
            apply_graph_operations(unlocked_actions, unlocked_edges, operations)[0],
            from_draft=self._stages_surgical_edit(unlocked) and bool(unlocked.draft),
            team_id=self.team_id,
        )

        def edit(state: WorkflowEditState, base_actions: list[dict], base_edges: list[dict]) -> dict:
            new_actions, new_edges = apply_graph_operations(base_actions, base_edges, operations)
            return self._validate_locked_content(
                state,
                {"actions": new_actions, "edges": new_edges},
                enforce_graph_structure=True,
                stages_draft=self._stages_surgical_edit(state),
                prerendered_emails=prerendered,
            )

        try:
            result = edit_workflow_content(
                team_id=self.team_id,
                user_id=self._actor_id(),
                hog_flow_id=workflow_ref.id,
                stage_if_protected=self._is_mcp_request(request),
                base_updated_at=request.data.get("base_updated_at"),
                edit=edit,
                changes_graph=True,
            )
        except WorkflowStale:
            raise StaleWorkflowUpdateError()
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        instance = self._written_workflow(result)

        self._report_schedules_paused(result, instance)
        # Explicit "updated" (the action name "graph" isn't in ACTIVITY_TYPES, which would fall back to
        # the indistinct "changed" and miss the describer's per-field rendering).
        self._log_activity(instance.id, instance.name, "updated", previous=result.previous, current=result.current)
        self._emit_resource_edited(instance)
        self._report_workflow_action(
            "hog_flow_graph_updated",
            instance,
            {"operations_count": len(operations), "routed_to_draft": result.routed_to_draft},
        )

        return Response(self.get_serializer(instance).data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "action_id",
                str,
                OpenApiParameter.PATH,
                description="Id of the function_email or email_sandbox step to edit.",
            )
        ],
        request=HogFlowActionEmailUpdateSerializer,
        responses={200: HogFlowSerializer},
    )
    @action(detail=True, methods=["PATCH"], url_path=r"actions/(?P<action_id>[^/.]+)/email")
    def action_email(self, request: Request, *args, **kwargs) -> Response:
        # Surgical email editing for one step: the library template patch's design ops applied to the
        # email embedded in a workflow action, with html re-rendered server-side so the design and the
        # sent content can't diverge. Rides the graph endpoint's draft/staleness/revision machinery.
        op_serializer = HogFlowActionEmailUpdateSerializer(data=request.data)
        op_serializer.is_valid(raise_exception=True)
        operations = op_serializer.validated_data.get("operations") or []
        email_patch = op_serializer.validated_data.get("email_patch") or {}
        sender = op_serializer.validated_data.get("sender")
        drop_own_sender_settings = op_serializer.validated_data["drop_own_sender_settings"]
        action_id = kwargs["action_id"]

        # Authorize + team-scope via the normal lookup; the service re-reads FOR UPDATE inside the transaction.
        unlocked = self._edit_state()
        if sender == "sandbox":
            self._check_sandbox_sender_available(request)
        if sender == "own" and not _all_verified(
            _patched_sender_ids(email_patch), verified_own_sender_ids(self.team.id)
        ):
            raise exceptions.ValidationError(
                {
                    "sender": "That sender's domain isn't verified yet. Verify it in the project's email settings, "
                    "or keep the PostHog test sender until then."
                }
            )

        # Rendering is a synchronous Unlayer HTTP call, so it runs before the transaction, against the
        # unlocked row — it must not extend the select_for_update hold. Draft routing is predicted the
        # same way the locked section decides it; if the routing or the design moves before the lock,
        # the apply conflicts.
        rendered: Optional[_RenderedActionEmailDesign] = None
        if operations:
            predicts_draft = self._stages_surgical_edit(unlocked)
            if predicts_draft and unlocked.draft:
                render_base = list(unlocked.draft.get("actions") or [])
            else:
                render_base = list(unlocked.actions or [])
            rendered = _render_action_email_operations(render_base, action_id, operations, team_id=self.team_id)

        def edit(state: WorkflowEditState, base_actions: list[dict], base_edges: list[dict]) -> dict:
            new_actions = _apply_action_email_edit(
                base_actions,
                action_id,
                email_patch,
                rendered,
                sender=sender,
                drop_own_sender_settings=drop_own_sender_settings,
            )
            if sender == "sandbox":
                provision_sandbox_sender(self.team, cast(User, request.user))
            return self._validate_locked_content(
                state,
                {"actions": new_actions},
                enforce_graph_structure=True,
                stages_draft=self._stages_surgical_edit(state),
            )

        # Same staleness and draft contract as /graph, but no action-redirect refresh or timing
        # reschedule: an email edit can't delete steps or change timing config.
        try:
            result = edit_workflow_content(
                team_id=self.team_id,
                user_id=self._actor_id(),
                hog_flow_id=unlocked.id,
                stage_if_protected=self._is_mcp_request(request),
                base_updated_at=request.data.get("base_updated_at"),
                edit=edit,
                changes_graph=False,
            )
        except WorkflowStale:
            raise StaleWorkflowUpdateError()
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        instance = self._written_workflow(result)

        self._log_activity(instance.id, instance.name, "updated", previous=result.previous, current=result.current)
        self._emit_resource_edited(instance)
        self._report_workflow_action(
            "hog_flow_action_email_updated",
            instance,
            {
                "operations_count": len(operations),
                "merged_fields": sorted(email_patch.keys()),
                "routed_to_draft": result.routed_to_draft,
                "sender": sender,
            },
        )

        return Response(self.get_serializer(instance).data)

    def _check_sandbox_sender_available(self, request: Request) -> None:
        if not isinstance(request.user, User):
            raise exceptions.ValidationError({"sender": "Switching to the PostHog test sender needs a signed-in user."})
        if not _can_set_up_sandbox_sender(self.team, request.user):
            raise exceptions.PermissionDenied(
                "Setting up the PostHog test sender needs edit access to all workflows in this project."
            )
        try:
            check_sandbox_sender_available(self.team, request.user)
        except SandboxSenderUnavailable as error:
            raise exceptions.ValidationError({"sender": str(error)})

    def _require_audience_confirm_token(self, request: Request, hog_flow: WorkflowRef) -> None:
        """Only meaningful for triggers that fan out to a person audience; see _trigger_has_audience."""
        confirm_token = request.data.get("confirm_token")
        if not confirm_token:
            raise exceptions.ValidationError(
                {
                    "confirm_token": (
                        "Required: preview the audience with workflows-blast-radius first - its response "
                        "carries the recipient count to confirm with the user and the confirm_token for "
                        "this dispatch."
                    )
                }
            )
        try:
            previewed = TimestampSigner(salt=_AUDIENCE_CONFIRM_SALT).unsign(
                confirm_token, max_age=AUDIENCE_CONFIRM_TOKEN_MAX_AGE
            )
        except SignatureExpired:
            raise exceptions.ValidationError(
                {"confirm_token": "Expired - preview the audience again with workflows-blast-radius."}
            )
        except BadSignature:
            raise exceptions.ValidationError(
                {"confirm_token": "Invalid - get one from a workflows-blast-radius preview."}
            )
        # The dispatch always fans out to the flow's stored trigger audience (the resolver reads the
        # trigger's filters; request filters are never forwarded), so the token must sign exactly
        # that - a token minted for other filters, or for an audience edited since the preview,
        # forces a re-preview of the real recipient set.
        if previewed != _audience_confirm_value(self.team_id, hog_flow.trigger_filters):
            raise exceptions.ValidationError(
                {
                    "confirm_token": (
                        "The audience changed since the preview - run workflows-blast-radius again with "
                        "the current filters and confirm the new count with the user."
                    )
                }
            )

    def _get_in_flight_counts(self, hog_flow: WorkflowEditState) -> Optional[dict]:
        # Best-effort: publish must not fail because the counting service is unreachable — the counts
        # are advisory ("N runs in flight will follow the new config"), not a gate. by_action and
        # position_unknown are None when the plugin server predates the per-action breakdown.
        try:
            res = get_hog_flow_in_flight_count(team_id=self.team_id, hog_flow_id=str(hog_flow.id))
            if res.status_code == 200:
                body = res.json()
                # The preview goes through its serializer, so a malformed count degrades instead of failing it.
                return {
                    "count": _int_or_none(body.get("count")),
                    "by_action": _step_counts_or_none(body.get("by_action")),
                    "position_unknown": _int_or_none(body.get("position_unknown")),
                }
            logger.warning(
                "Failed to fetch in-flight run count for workflow",
                hog_flow_id=str(hog_flow.id),
                status_code=res.status_code,
            )
        except Exception:
            logger.warning(
                "Failed to fetch in-flight run count for workflow", hog_flow_id=str(hog_flow.id), exc_info=True
            )
        return None

    def _build_publish_impact(self, hog_flow: WorkflowEditState, counts: Optional[dict]) -> dict:
        return workflow_publish_impact(
            team_id=hog_flow.team_id,
            hog_flow_id=hog_flow.id,
            by_action_counts=counts.get("by_action") if counts else None,
            position_unknown=counts.get("position_unknown") if counts else None,
        )

    @extend_schema(
        request=HogFlowPublishRequestSerializer,
        responses={200: HogFlowPublishResponseSerializer},
        extensions=_BROADCAST_DOCS,
    )
    @action(detail=True, methods=["POST"])
    def publish(self, request: Request, *args, **kwargs) -> Response:
        # Promote the staged draft to the live config. Two-step by design: a call without confirm only
        # echoes impact (how many runs are in flight), so callers — especially agents — never publish blind.
        param_serializer = HogFlowPublishRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)
        confirm = param_serializer.validated_data["confirm"]

        instance = self._edit_state()
        if not confirm:
            if not instance.draft:
                raise exceptions.ValidationError("This workflow has no staged draft to publish.")
            counts = self._get_in_flight_counts(instance)
            preview = HogFlowPublishResponseSerializer(
                {
                    "published": False,
                    "in_flight_runs": counts.get("count") if counts else None,
                    "draft_updated_at": instance.draft_updated_at,
                    "confirm_token": mint_publish_confirm_token(instance),
                    "impact": self._build_publish_impact(instance, counts),
                    "moves_to_sandbox_sender": publish_moves_to_sandbox_sender(
                        status=instance.status, live_actions=instance.actions, draft=instance.draft
                    ),
                }
            )
            return Response(preview.data)

        confirm_token = param_serializer.validated_data.get("confirm_token")
        if not confirm_token:
            raise exceptions.ValidationError(
                {
                    "confirm_token": (
                        "Required when confirming a publish — call publish without confirm first to preview "
                        "the impact and get a token."
                    )
                }
            )
        try:
            previewed_value = TimestampSigner(salt=_PUBLISH_CONFIRM_SALT).unsign(
                confirm_token, max_age=PUBLISH_CONFIRM_TOKEN_MAX_AGE
            )
        except SignatureExpired:
            raise exceptions.ValidationError(
                {"confirm_token": "Expired — preview the publish again to get a fresh token."}
            )
        except BadSignature:
            raise exceptions.ValidationError(
                {
                    "confirm_token": (
                        "Invalid — call publish without confirm first to preview the impact and get a token."
                    )
                }
            )

        # A valid token names a draft that existed at the preview, so a missing one was published or discarded since.
        if not instance.draft:
            raise StaleWorkflowUpdateError()

        # Publishing writes the draft to the live row, so its documents render against the live steps, before the lock.
        prerendered = _prerender_email_documents(
            instance, list(instance.draft.get("actions") or []), from_draft=False, team_id=self.team_id
        )

        def validate(state: WorkflowEditState, content: dict) -> dict:
            try:
                return self._validate_locked_content(state, content, prerendered_emails=prerendered)
            except exceptions.ValidationError as error:
                action_errors: Any = error.detail.get("actions") if isinstance(error.detail, dict) else None
                actions = content.get("actions")
                # ListField reports child errors keyed by index rather than as a list.
                if isinstance(action_errors, dict) and isinstance(actions, list):
                    errors_by_index = [action_errors.get(index) for index in range(len(actions))]
                    raise exceptions.ValidationError(
                        {"actions": _describe_action_errors(errors_by_index, actions, "publish these changes")}
                    )
                raise

        try:
            result = publish_draft(
                team_id=self.team_id,
                user_id=self._actor_id(),
                hog_flow_id=instance.id,
                previewed_value=previewed_value,
                validate=validate,
                sandbox_sender_warned=param_serializer.validated_data.get("sandbox_sender_warned"),
            )
        except (WorkflowHasNoDraft, WorkflowStale):
            raise StaleWorkflowUpdateError()
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        locked = self._written_workflow(result)

        self._report_schedules_paused(result, locked)
        self._log_activity(locked.id, locked.name, "published", previous=result.previous, current=result.current)
        self._emit_resource_edited(locked)
        self._report_workflow_action("hog_flow_draft_published", locked)

        published = HogFlowPublishResponseSerializer(
            {
                "published": True,
                "in_flight_runs": None,
                "draft_updated_at": None,
                "confirm_token": None,
                "impact": None,
                "moves_to_sandbox_sender": None,
                "workflow": locked,
            },
            context=self.get_serializer_context(),
        )
        return Response(published.data)

    @extend_schema(request=None, responses={200: HogFlowSerializer})
    @action(detail=True, methods=["POST"])
    def discard_draft(self, request: Request, *args, **kwargs):
        workflow_ref = self._workflow_ref()
        result = discard_draft(team_id=self.team_id, hog_flow_id=workflow_ref.id)
        instance = self._written_workflow(result)

        self._log_activity(
            instance.id, instance.name, "draft_discarded", previous=result.previous, current=result.current
        )
        self._emit_resource_edited(instance)
        self._report_workflow_action("hog_flow_draft_discarded", instance)

        return Response(self.get_serializer(instance).data)

    @extend_schema(responses={200: HogFlowInFlightSerializer})
    @action(detail=True, methods=["GET"], url_path="in_flight", filter_backends=[], pagination_class=None)
    def in_flight(self, request: Request, *args, **kwargs):
        instance = self.get_object()
        cache_key = f"hog_flow_in_flight:{self.team_id}:{instance.id}"
        counts = cache.get(cache_key)
        if counts is None:
            counts = self._get_in_flight_counts(instance)
            if counts is not None:
                cache.set(cache_key, counts, IN_FLIGHT_CACHE_SECONDS)
        # An unreachable counting service yields nulls, not an error. A failed count is not cached.
        return Response(HogFlowInFlightSerializer(counts or dict.fromkeys(HogFlowInFlightSerializer().fields)).data)

    @extend_schema(responses={200: HogFlowRevisionBasicSerializer(many=True)})
    # filter_backends=[]: don't inherit the viewset's HogFlow filterset — its fields would be
    # advertised as query params in the generated contract but silently ignored here.
    @action(detail=True, methods=["GET"], filter_backends=[])
    def revisions(self, request: Request, *args, **kwargs):
        # Version history: one snapshot per live-content change, newest first. Content is fetched
        # per-version via the detail endpoint — the list stays light.
        instance = self._workflow_ref()
        return facade_page_response(
            self,
            lambda page: list_revisions(instance.id, page),
            serializer_class=HogFlowRevisionBasicSerializer,
        )

    @extend_schema(
        parameters=[OpenApiParameter("version", int, OpenApiParameter.PATH, description="Workflow version to fetch.")],
        responses={200: HogFlowRevisionSerializer},
    )
    @action(detail=True, methods=["GET"], url_path=r"revisions/(?P<version>\d+)")
    def revision_detail(self, request: Request, version: Optional[str] = None, *args, **kwargs):
        instance = self._workflow_ref()
        revision = get_revision(hog_flow_id=instance.id, version=int(version or 0))
        if revision is None:
            raise exceptions.NotFound("No such revision for this workflow.")
        return Response(HogFlowRevisionSerializer(revision).data)

    @extend_schema(
        parameters=[
            OpenApiParameter("version", int, OpenApiParameter.PATH, description="Workflow version to restore.")
        ],
        request=HogFlowRevisionRestoreRequestSerializer,
        responses={200: HogFlowSerializer},
    )
    @action(detail=True, methods=["POST"], url_path=r"revisions/(?P<version>\d+)/restore")
    def restore_revision(self, request: Request, version: Optional[str] = None, *args: Any, **kwargs: Any) -> Response:
        # Rollback (or roll-forward) = copy the revision's content into the draft, then go through
        # the normal publish preview + confirm. Nothing here touches the live config, so the impact
        # of the rollback is always previewed and confirmed like any other publish.
        param_serializer = HogFlowRevisionRestoreRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)

        workflow_ref = self._workflow_ref()
        restored_version = int(version or 0)
        try:
            result = restore_revision(
                hog_flow_id=workflow_ref.id,
                version=restored_version,
                overwrite=param_serializer.validated_data["overwrite"],
                expected_draft_updated_at=param_serializer.validated_data.get("expected_draft_updated_at"),
            )
        except WorkflowRevisionNotFound:
            raise exceptions.NotFound("No such revision for this workflow.")
        except WorkflowDraftExists:
            raise DraftExistsError()
        except WorkflowDraftChanged:
            raise StaleWorkflowUpdateError()
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        locked = self._written_workflow(result)

        self._log_activity(
            locked.id, locked.name, "revision_restored", previous=result.previous, current=result.current
        )
        self._emit_resource_edited(locked)
        self._report_workflow_action("hog_flow_revision_restored", locked, {"version": restored_version})

        return Response(self.get_serializer(locked).data)

    @extend_schema(
        methods=["GET"],
        parameters=[
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                description="Only return proposals in this status (suggested, approved, rejected, applied).",
                enum=[choice.value for choice in WorkflowProposalStatus],
            )
        ],
        responses={200: WorkflowProposalSerializer(many=True)},
    )
    @extend_schema(
        methods=["POST"], request=WorkflowProposalCreateSerializer, responses={201: WorkflowProposalSerializer}
    )
    @action(detail=True, methods=["GET", "POST"], filter_backends=[])
    def proposals(self, request: Request, *args, **kwargs):
        """Agent-authored changes to this workflow, awaiting a human's decision.

        Creating one stages nothing: a proposal only reaches the workflow's draft once a human
        approves it, and only reaches the live config once someone publishes that draft.
        """
        instance = self._edit_state()

        # DRF routes HEAD to the GET handler, and the scope gate reads it as a read.
        if request.method in ("GET", "HEAD"):
            requested_status = request.query_params.get("status")
            if requested_status and requested_status not in WorkflowProposalStatus.values:
                raise exceptions.ValidationError(
                    {"status": f"Must be one of: {', '.join(WorkflowProposalStatus.values)}."}
                )
            self._proposals_hog_flow = instance
            return facade_page_response(
                self,
                lambda page: list_proposals(hog_flow_id=instance.id, status=requested_status or None, page=page),
                serializer_class=WorkflowProposalSerializer,
            )

        param_serializer = WorkflowProposalCreateSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        source_id = params.get("source_id") or None

        # A retry names the suggestion it already made, which is still in someone's queue whatever the switch says now.
        retry_of = get_proposal_by_source_id(hog_flow_id=instance.id, source_id=source_id) if source_id else None
        if retry_of:
            self._notify_proposal_filed(retry_of.id)
            return Response(
                WorkflowProposalSerializer(retry_of, context={"hog_flow": instance}).data, status=status.HTTP_200_OK
            )

        # A version the workflow has not reached names nothing, and the outcome read spans versions.
        if params["base_version"] > instance.version:
            raise exceptions.ValidationError(
                {"base_version": f"This workflow is on version {instance.version}, so there is nothing later to read."}
            )

        # Reading the queue stays open while the flag is on; the workflow's opt-in only gates producing a new one.
        if instance.status != HogFlowState.ACTIVE:
            raise WorkflowNotLiveError()
        if not is_optimization_enabled(instance.id):
            raise WorkflowNotOptimisedError()

        live_content = snapshot_flow_content(instance)
        # Proposal content is stored in plaintext like a revision snapshot, so secrets are stripped.
        content = strip_proposal_secrets(dict(params["content"]), live_content)

        if "actions" in content or "edges" in content:
            merged = merge_proposal_content(live_content, content)
            try:
                # Warnings are fine to ignore; only raised errors mean the graph could not run.
                validate_graph(merged.get("actions") or [], merged.get("edges") or [], merged.get("abort_action"))
            except serializers.ValidationError as error:
                raise exceptions.ValidationError(
                    {
                        "content": [
                            "The proposed change does not describe a runnable workflow. Note that steps merge "
                            "by `id` while `edges` replaces the whole list, so an edge to a step that no longer "
                            "exists is the usual cause.",
                            *_flatten_graph_errors(error),
                        ]
                    }
                )
            # Publish revalidates the draft with the workflow serializer; run it here, where the producer can fix what it refuses.
            # Validation recovers stored secrets into the inputs it is given, and the merge shares
            # the dicts of steps the proposal adds, so a shallow copy would leak a draft secret.
            draft_serializer = self.get_serializer(instance, data=deepcopy(merged), partial=True)
            if not draft_serializer.is_valid():
                raise exceptions.ValidationError(
                    {
                        "content": [
                            "Publishing this change would be refused, so it cannot be suggested as it is.",
                            *_flatten_graph_errors(serializers.ValidationError(dict(draft_serializer.errors))),
                        ]
                    }
                )
            content = as_the_serializer_stores_it(content, draft_serializer.validated_data)

        step_id = params.get("step_id") or None
        if step_id:
            # The reading and the outcome are keyed on this step, so it has to exist.
            known_steps = {item_id(item) for item in snapshot_flow_content(instance).get("actions") or []}
            added_steps = {item_id(item) for item in content.get("actions") or []}
            if step_id not in known_steps and step_id not in added_steps:
                raise exceptions.ValidationError(
                    {"step_id": "Name a step this workflow has, or one the suggestion adds."}
                )

        # The producer's numbers are its own claim; PostHog's reading of the same step and version sits beside them.
        # `measured` is the server's word, so a producer's own copy of that key never survives a failed read.
        evidence = dict(params.get("evidence") or {})
        evidence.pop("measured", None)
        conversion_error = conversion_evidence_error(
            hog_flow_id=instance.id,
            evidence=evidence,
            changes=content,
            live=snapshot_flow_content(instance),
            base_version=params["base_version"],
            now=django_timezone.now(),
        )
        if conversion_error:
            raise exceptions.ValidationError({"evidence": conversion_error})
        measured = self._measure_evidence(instance, params["base_version"], step_id, evidence)
        sample_error = conversion_sample_error(
            hog_flow_id=instance.id,
            live=snapshot_flow_content(instance),
            base_version=params["base_version"],
            step_id=step_id,
            changes=content,
            evidence=evidence,
            measured=measured,
        )
        if sample_error:
            raise exceptions.ValidationError({"evidence": sample_error})
        if measured is not None:
            evidence["measured"] = measured

        created = create_proposal(
            hog_flow_id=instance.id,
            title=params["title"],
            rationale=params["rationale"],
            content=content,
            evidence=evidence,
            step_id=step_id,
            base_version=params["base_version"],
            source_id=source_id,
        )
        proposal = created.proposal
        if not created.created:
            self._notify_proposal_filed(proposal.id)
            return Response(
                WorkflowProposalSerializer(proposal, context={"hog_flow": instance}).data, status=status.HTTP_200_OK
            )
        self._report_workflow_action(
            "hog_flow_proposal_created",
            instance,
            {"proposal_id": str(proposal.id)},
        )
        self._notify_proposal_filed(proposal.id)
        return Response(
            WorkflowProposalSerializer(proposal, context={"hog_flow": instance}).data, status=status.HTTP_201_CREATED
        )

    def _notify_proposal_filed(self, proposal_id: uuid_mod.UUID) -> None:
        # Retries call this too, so a failed delivery is repaired; per-proposal keys stop a second send.
        try:
            notify_proposal_filed(team_id=self.team_id, proposal_id=proposal_id, filed_by_user_id=self._actor_id())
        except Exception as error:
            # A failed notification must not fail the filing: the suggestion is already stored and listed.
            capture_exception(error)

    @extend_schema(
        parameters=[
            OpenApiParameter("proposal_id", OpenApiTypes.UUID, OpenApiParameter.PATH, description="Proposal to fetch.")
        ],
        responses={200: WorkflowProposalSerializer},
    )
    @action(detail=True, methods=["GET"], url_path=r"proposals/(?P<proposal_id>[^/.]+)", filter_backends=[])
    def proposal_detail(self, request: Request, proposal_id: Optional[str] = None, *args, **kwargs):
        instance = self._workflow_ref()
        proposal = self._get_proposal_or_404(instance, proposal_id)
        return Response(WorkflowProposalSerializer(proposal, context={"hog_flow": instance}).data)

    def _get_proposal_or_404(
        self, hog_flow: WorkflowRef | WorkflowEditState, proposal_id: Optional[str]
    ) -> WorkflowProposalRecord:
        parsed = _parse_uuid_or_none(proposal_id)
        if parsed is None:
            raise exceptions.NotFound("No such suggestion for this workflow.")
        proposal = get_proposal(team_id=self.team_id, hog_flow_id=hog_flow.id, proposal_id=parsed)
        if proposal is None:
            raise exceptions.NotFound("No such suggestion for this workflow.")
        return proposal

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "proposal_id", OpenApiTypes.UUID, OpenApiParameter.PATH, description="Proposal to approve."
            )
        ],
        request=WorkflowProposalApproveRequestSerializer,
        responses={200: WorkflowProposalSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path=r"proposals/(?P<proposal_id>[^/.]+)/approve",
        filter_backends=[],
    )
    def approve_proposal(
        self, request: Request, proposal_id: Optional[str] = None, *args: Any, **kwargs: Any
    ) -> Response:
        # Approval only stages into the draft, like restore_revision; publish still previews and confirms.
        param_serializer = WorkflowProposalApproveRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)

        workflow_ref = self._workflow_ref()
        parsed_proposal_id = _parse_uuid_or_none(proposal_id)
        if parsed_proposal_id is None:
            raise exceptions.NotFound("No such suggestion for this workflow.")

        def check_runnable(merged: dict) -> None:
            try:
                validate_graph(merged.get("actions") or [], merged.get("edges") or [], merged.get("abort_action"))
            except serializers.ValidationError as error:
                raise ProposalNotRunnableError(_flatten_graph_errors(error))

        try:
            approval = approve_proposal(
                team_id=self.team_id,
                workflow_team_id=workflow_ref.team_id,
                hog_flow_id=workflow_ref.id,
                proposal_id=parsed_proposal_id,
                overwrite=param_serializer.validated_data["overwrite"],
                expected_draft_updated_at=param_serializer.validated_data.get("expected_draft_updated_at"),
                resolved_by_id=request.user.pk if request.user.is_authenticated else None,
                check_runnable=check_runnable,
            )
        except WorkflowProposalNotFound:
            raise exceptions.NotFound("No such suggestion for this workflow.")
        except WorkflowProposalResolved:
            raise ProposalAlreadyResolvedError()
        except WorkflowDraftExists:
            raise DraftExistsError()
        except WorkflowProposalConflicts as conflicts:
            raise ProposalOutOfDateError(conflicts.conflicts)
        except WorkflowDraftChanged:
            raise StaleWorkflowUpdateError()
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        locked = workflow_from_fields(
            fields=approval.current,
            user_access_control=None if is_service_auth(request) else self.user_access_control,
        )
        locked_proposal = approval.proposal

        self._log_activity(
            locked.id, locked.name, "proposal_approved", previous=approval.previous, current=approval.current
        )
        self._emit_resource_edited(locked)
        self._report_workflow_action("hog_flow_proposal_approved", locked, {"proposal_id": str(locked_proposal.id)})
        return Response(WorkflowProposalSerializer(locked_proposal, context={"hog_flow": locked}).data)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "proposal_id", OpenApiTypes.UUID, OpenApiParameter.PATH, description="Proposal to read outcomes for."
            ),
        ],
        responses={200: WorkflowProposalOutcomeSerializer},
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path=r"proposals/(?P<proposal_id>[^/.]+)/outcome",
        filter_backends=[],
    )
    def proposal_outcome(self, request: Request, proposal_id: Optional[str] = None, *args, **kwargs):
        """What the change did: the target metric and its counter-metrics, before and after.

        Both sides are read from the per-version metric series, so "before" is the version the
        suggestion was written against and "after" is the version it went live as. Each number
        carries its own `n`, and anything under the minimum sample is flagged rather than presented
        as a result — a verdict off twenty sends is the loop's most embarrassing failure mode.
        Comparing two windows is not a controlled experiment; that is what the A/B step is for.
        """
        instance = self._workflow_ref()
        proposal = self._get_proposal_or_404(instance, proposal_id)
        # The read below goes to ClickHouse, which refuses an untagged query.
        tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)
        return Response(
            WorkflowProposalOutcomeSerializer(
                proposal_outcome(team_id=self.team_id, hog_flow_id=instance.id, proposal_id=proposal.id)
            ).data
        )

    def _measure_evidence(
        self, hog_flow: WorkflowEditState, base_version: int, step_id: Optional[str], evidence: dict
    ) -> Optional[dict]:
        """PostHog's own reading of the metrics a suggestion is about, taken when it is filed.

        Same read as the outcome's "before" side, over the producer's window when it names a
        relative one or an absolute interval. A read that fails leaves the suggestion filed with
        the producer's numbers only, which the page labels as unverified."""
        window = evidence.get("window") if isinstance(evidence.get("window"), str) else None
        bounds = absolute_window(window, django_timezone.now())
        if bounds is None and (not window or not re.fullmatch(r"-\d+[dh]", window)):
            window = "-7d"
        try:
            after_date = (
                bounds.start
                if bounds
                else relative_date_parse_with_delta_mapping(window or "-7d", self.team.timezone_info)[0]
            )
            before_date = bounds.end if bounds else None
            tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)
            reading = version_outcome(
                team_id=self.team_id,
                hog_flow_id=hog_flow.id,
                versions=[base_version],
                after=after_date,
                before=before_date,
                step_id=step_id,
                target=target_metric_in(evidence),
                live=snapshot_flow_content(hog_flow),
            )
        except Exception:
            logger.exception("workflow_proposal: could not measure evidence", extra={"hog_flow_id": str(hog_flow.id)})
            return None
        if reading is None:
            return None
        return {**reading, "window": window}

    @extend_schema(
        parameters=[
            OpenApiParameter("proposal_id", OpenApiTypes.UUID, OpenApiParameter.PATH, description="Proposal to reject.")
        ],
        request=WorkflowProposalRejectRequestSerializer,
        responses={200: WorkflowProposalSerializer},
    )
    @action(
        detail=True,
        methods=["POST"],
        url_path=r"proposals/(?P<proposal_id>[^/.]+)/reject",
        filter_backends=[],
    )
    def reject_proposal(self, request: Request, proposal_id: Optional[str] = None, *args, **kwargs):
        param_serializer = WorkflowProposalRejectRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)

        instance = self._workflow_ref()
        with transaction.atomic():
            proposal = self._get_proposal_or_404(instance, proposal_id)
            locked_proposal = lock_proposal(team_id=self.team_id, proposal_id=proposal.id)
            if locked_proposal.status != WorkflowProposalStatus.SUGGESTED:
                raise ProposalAlreadyResolvedError()
            locked_proposal = resolve_proposal(
                team_id=self.team_id,
                proposal_id=locked_proposal.id,
                status=WorkflowProposalStatus.REJECTED,
                resolved_by_id=request.user.pk if request.user.is_authenticated else None,
                rejection_reason=param_serializer.validated_data.get("reason", "").strip(),
            )

        self._log_activity(instance.id, instance.name, "proposal_rejected")
        self._report_workflow_action("hog_flow_proposal_rejected", instance, {"proposal_id": str(locked_proposal.id)})
        return Response(WorkflowProposalSerializer(locked_proposal, context={"hog_flow": instance}).data)

    @extend_schema(request=HogFlowOptimizationSerializer, responses={200: HogFlowOptimizationSerializer})
    @action(detail=True, methods=["GET", "POST"], url_path="optimization", filter_backends=[])
    def optimization(self, request: Request, *args, **kwargs):
        """Whether PostHog may suggest changes to this workflow.

        Turning it off stops new suggestions. Suggestions already made are left alone: someone
        still has them to resolve.
        """
        instance = self._workflow_ref()

        if request.method == "POST":
            param_serializer = HogFlowOptimizationSerializer(data=request.data)
            param_serializer.is_valid(raise_exception=True)
            enabled = param_serializer.validated_data["enabled"]
            if enabled and instance.status != HogFlowState.ACTIVE:
                raise WorkflowNotLiveError()
            # Suggestions judge email opens and clicks. Turning it off stays open, so a workflow already
            # on can still be switched off after it loses its email step.
            if enabled and not instance.has_email_step:
                raise WorkflowHasNoEmailStepError()
            if enabled and not is_optimization_enabled(instance.id):
                refusal = suggestions_scout_refusal(
                    self.team, acting_user=cast(User, request.user), may_grant=self._may_grant_scout(request)
                )
                if refusal is not None:
                    raise exceptions.ValidationError({"enabled": SUGGESTIONS_REFUSAL_MESSAGES[str(refusal)]})
            changed = set_optimization_enabled(hog_flow_id=instance.id, enabled=enabled)
            if changed:
                self._log_activity(
                    instance.id, instance.name, "optimization_enabled" if enabled else "optimization_disabled"
                )
                self._report_workflow_action(
                    "hog_flow_optimization_enabled" if enabled else "hog_flow_optimization_disabled", instance
                )
                self._sync_suggestions_scout(request)
        else:
            enabled = is_optimization_enabled(instance.id)

        scout_status = suggestions_scout_status(self.team)
        sample = None
        # Off, the sample tells the person what to expect before they turn it on. On, only a running scout is
        # held back by it, so the metrics read is skipped while the scout is paused or in dry run.
        if not enabled or scout_status == SuggestionsScoutStatus.RUNNING:
            tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)
            try:
                sample = suggestions_sample(team_id=self.team_id, hog_flow_id=instance.id)
            except Exception as error:
                # The sample only adds a line of copy, so a failed metrics read must not fail the setting.
                capture_exception(error)
        schedule = suggestions_scout_schedule(self.team) if scout_status == SuggestionsScoutStatus.RUNNING else None
        return Response(
            HogFlowOptimizationSerializer(
                {"enabled": enabled, "scout_status": scout_status, "sample": sample, "schedule": schedule}
            ).data
        )

    def _may_grant_scout(self, request: Request) -> bool:
        # Switching the scout on grants a write scope that its runs use as this person, so a scoped API
        # key has to carry that scope itself, whichever way it toggles.
        token_scopes = get_authenticator_scopes(request.successful_authenticator)
        scoped_team_ids = get_authenticator_scoped_team_ids(request.successful_authenticator)
        # The scout lives on the project, so a key limited to one of its environments may not grant it.
        project_id = self.team.parent_team_id or self.team.id
        return (token_scopes is None or "*" in token_scopes or PROPOSAL_WRITE_SCOPE in token_scopes) and (
            scoped_team_ids is None or project_id in scoped_team_ids
        )

    def _sync_suggestions_scout(self, request: Request) -> None:
        # A failure never fails the toggle.
        try:
            sync_suggestions_scout(
                self.team, acting_user=cast(User, request.user), may_grant=self._may_grant_scout(request)
            )
        except Exception as error:
            capture_exception(error)

    def _require_replay_vision_caller_access(self, request: Request, actions: Any) -> None:
        # A live test or a manual run starts the Replay Vision step as the workflow's owner, on sessions the caller
        # can pick, so the caller needs the access that saving the step needs.
        missing_scopes = _replay_vision_missing_scopes(request)
        for step in actions if isinstance(actions, list) else []:
            config = (step.get("config") or {}) if isinstance(step, dict) else {}
            if config.get("template_id") != _REPLAY_VISION_TEMPLATE_ID:
                continue
            if missing_scopes:
                raise InsufficientScope(missing_scopes, detail=_replay_vision_scope_message(missing_scopes[0]))
            error = _replay_vision_step_error(request, self.team, config.get("inputs"))
            if error is not None:
                raise exceptions.PermissionDenied(error)

    def _require_project_wide_editor_access_to_test_unsaved_workflows(self) -> None:
        # An unsaved workflow has no row for the object check, so a grant on any one workflow would let it through.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id),
            action=Action.EDIT,
        ):
            raise exceptions.PermissionDenied("You need edit access to workflows to test a workflow before it's saved.")

    def _send_as_saved_template(self, payload: dict[str, Any], template_id: str | None) -> None:
        if template_id is None:
            return
        config = _saved_template_test_step(payload).setdefault("config", {})
        template = self._testable_template(template_id)
        config.pop("message_category_id", None)
        config.pop("message_category_type", None)
        if template.message_category_id is not None:
            config["message_category_id"] = str(template.message_category_id)
        if template.message_category_type is not None:
            config["message_category_type"] = template.message_category_type

    def _testable_template(self, template_id: str) -> TemplateTestCategory:
        try:
            template = get_template_test_category(self.team_id, template_id)
        except MessageTemplateMissing:
            raise exceptions.NotFound("This template doesn't exist. It may have been deleted.")
        except (MarketingTemplate, TemplateNotSendable) as e:
            raise exceptions.ValidationError({"message_template_id": str(e)})
        if template.sensitive:
            raise exceptions.ValidationError(
                {
                    "message_template_id": (
                        "The PostHog test sender can't send sensitive emails, because it keeps a copy of each email."
                    )
                }
            )
        return template

    @extend_schema(request=HogFlowInvocationSerializer, responses={200: _FallbackSerializer})
    @action(detail=True, methods=["POST"])
    def invocations(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        hog_flow: Optional[WorkflowEditState]
        try:
            hog_flow = self._edit_state()
        except exceptions.NotFound:
            # Only a genuinely missing workflow lands here (e.g. testing from the builder before first
            # save) — fall back to testing the submitted payload. Permission failures never reach this
            # fallback: a resource-level denial 403s upstream before this method runs, and an object-level
            # PermissionDenied from the lookup is deliberately not caught, so it surfaces as a 403.
            hog_flow = None

        serializer = HogFlowInvocationSerializer(
            data=request.data, context={**self.get_serializer_context(), "instance": hog_flow}
        )
        serializer.is_valid(raise_exception=True)

        payload = dict(serializer.validated_data)
        self._send_as_saved_template(payload, payload.pop("message_template_id", None))
        if payload.pop("use_draft", False):
            # The staged draft was validated when written, so it goes to the executor inline exactly
            # like an explicit configuration override — workers never read (or cache) the draft column.
            if payload.get("configuration"):
                raise exceptions.ValidationError(
                    {"use_draft": "Pass either use_draft or an explicit configuration override, not both."}
                )
            if not hog_flow or not hog_flow.draft:
                raise exceptions.ValidationError(
                    {
                        "use_draft": (
                            "This workflow has no staged draft to test. Stage one by editing the "
                            "workflow first, or omit use_draft to test the live config."
                        )
                    }
                )
            # The draft's actions are stripped of secrets, and this inline path bypasses the worker's
            # manager (which normally decrypts), so fold the draft's secrets back in before dispatch.
            draft = dict(hog_flow.draft)
            draft_secrets = merge_secret_maps(hog_flow.encrypted_inputs, hog_flow.draft_encrypted_inputs)
            if isinstance(draft.get("actions"), list):
                draft["actions"] = rehydrate_flow_secrets(draft["actions"], draft_secrets)
            payload["configuration"] = draft

        configuration = payload.get("configuration") or {}
        # The worker runs `{...stored, ...configuration}`, so a field the request omits runs as stored.
        actions = configuration["actions"] if "actions" in configuration else (hog_flow.actions if hog_flow else [])
        require_sandbox_runtime(actions)

        test_run_row = None
        if not payload.get("mock_async_functions", True):
            if hog_flow is None:
                self._require_project_wide_editor_access_to_test_unsaved_workflows()
            self._require_replay_vision_caller_access(request, actions)
            step_ids = [
                step_id for step_id in _test_sender_step_ids(actions) if step_id == payload.get("current_action_id")
            ]
            if step_ids:
                self._try_to_set_up_sandbox_sender("test", hog_flow.id if hog_flow else None, step_ids)
            test_run_row = log_workflow_test_run(
                actor=self._activity_actor(),
                workflow_id=hog_flow.id if hog_flow else None,
                name=configuration.get("name") or (hog_flow.name if hog_flow else None),
                actions=actions,
                current_action_id=payload.get("current_action_id"),
                encrypted_inputs=hog_flow.encrypted_inputs if hog_flow and "actions" not in configuration else None,
            )

        res = create_hog_flow_invocation_test(
            team_id=self.team_id,
            hog_flow_id=str(hog_flow.id) if hog_flow else "new",
            payload=payload,
        )
        record_workflow_test_run_origins(
            test_run_row,
            res,
            secret_inputs=[hog_flow.encrypted_inputs, hog_flow.draft_encrypted_inputs] if hog_flow else None,
        )

        if res.status_code != 200:
            return Response({"status": "error", "message": res.json()["error"]}, status=res.status_code)

        body = res.json()
        # A reported host can hold a stored secret. The audit row keeps the redacted origins.
        body.pop("request_origins", None)
        return Response(body)

    @extend_schema(request=ApplyUtmDefaultsRequestSerializer, responses=ApplyUtmDefaultsResponseSerializer)
    @action(methods=["POST"], detail=False)
    def apply_utm_defaults(self, request: Request, **kwargs: object) -> Response:
        # Rewrites every workflow in the project, so object-level access to one workflow is not enough.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.EDIT
        ):
            raise exceptions.PermissionDenied("You need edit access to workflows to update their emails.")

        params_serializer = ApplyUtmDefaultsRequestSerializer(data=request.data)
        params_serializer.is_valid(raise_exception=True)
        dry_run = params_serializer.validated_data["dry_run"]
        enable_where_off = params_serializer.validated_data["enable_where_off"]

        defaults = load_team_utm_defaults(self.team_id)
        pending_schedule_flow_ids = flow_ids_with_active_schedule(self.team_id)
        flow_ids = list(
            HogFlow.objects.filter(team_id=self.team_id)
            .exclude(status=HogFlow.State.ARCHIVED)
            .order_by("id")
            .values_list("id", flat=True)
        )

        result = {
            "emails_updated": 0,
            "workflows_updated": 0,
            "active_workflows_updated": 0,
            "emails_turned_on": 0,
            "emails_off": 0,
            "workflows_failed": 0,
            "workflows_without_access": 0,
        }
        # Workflows that share an email template look it up once for the whole apply.
        template_cache: TemplateCache = {}
        edits: EditedWorkflows = []
        # Workers reload once at the end instead of once per saved workflow.
        with defer_hog_flow_reloads():
            # Full rows hold every live and staged graph, so read them in bounded batches.
            for start in range(0, len(flow_ids), UTM_APPLY_BATCH_SIZE):
                batch = HogFlow.objects.filter(
                    team_id=self.team_id, id__in=flow_ids[start : start + UTM_APPLY_BATCH_SIZE]
                )
                for flow in batch.order_by("id"):
                    self._apply_utm_defaults_scan_flow(
                        flow,
                        defaults,
                        pending_schedule_flow_ids,
                        dry_run,
                        enable_where_off,
                        result,
                        template_cache,
                        edits,
                    )

        if not dry_run:
            self._publish_utm_defaults_edits(edits)
            self._report_utm_defaults_applied(result, enable_where_off)
        return Response(ApplyUtmDefaultsResponseSerializer(result).data)

    def _apply_utm_defaults_scan_flow(
        self,
        flow: HogFlow,
        defaults: TeamUtmDefaults,
        pending_schedule_flow_ids: set[uuid_mod.UUID],
        dry_run: bool,
        enable_where_off: bool,
        result: dict[str, int],
        template_cache: TemplateCache,
        edits: EditedWorkflows,
    ) -> None:
        if not is_utm_apply_eligible(flow, flow.id in pending_schedule_flow_ids):
            return
        all_on = plan_flow_utm_update(flow.actions or [], flow.draft, defaults, enable_where_off=True)
        if all_on is None:
            return
        # Edit access to workflows in general can be narrowed on a single workflow.
        if not authorization.check(
            resource=Resource(
                type=ResourceType.HOG_FLOW,
                id=str(flow.pk),
                project_id=self.team_id,
                created_by_id=flow.created_by_id,
            ),
            action=Action.EDIT,
        ):
            result["workflows_without_access"] += 1
            return
        result["emails_off"] += all_on.emails_turned_on
        plan = all_on if enable_where_off else plan_flow_utm_update(flow.actions or [], flow.draft, defaults, False)
        if plan is None:
            return
        status = flow.status
        if not dry_run:
            try:
                applied = self._apply_utm_defaults_to_flow(flow, defaults, enable_where_off, template_cache, edits)
            except serializers.ValidationError as e:
                logger.warning("utm_defaults_apply_failed", hog_flow_id=str(flow.id), error=str(e.detail))
                result["workflows_failed"] += 1
                return
            except Exception as e:
                # The failed workflow rolled back, and the ones already saved stay saved, so report it and go on.
                logger.exception("utm_defaults_apply_failed", hog_flow_id=str(flow.id))
                capture_exception(e)
                result["workflows_failed"] += 1
                return
            # Another request changed the workflow after the scan, so count what was saved under the lock.
            if applied is None:
                return
            plan = applied.plan
            status = str(applied.write.current["status"])
        result["emails_updated"] += plan.emails_updated
        result["emails_turned_on"] += plan.emails_turned_on
        result["workflows_updated"] += 1
        # A change only to the staged draft reaches live sends when someone publishes the draft.
        if status == HogFlow.State.ACTIVE and plan.actions is not None:
            result["active_workflows_updated"] += 1

    def _apply_utm_defaults_to_flow(
        self,
        flow: HogFlow,
        defaults: TeamUtmDefaults,
        enable_where_off: bool,
        template_cache: TemplateCache,
        edits: EditedWorkflows,
    ) -> Optional[UtmDefaultsWriteResult]:
        def validate_live(state: WorkflowEditState, actions: list[dict]) -> dict:
            serializer = self.get_serializer(
                state,
                data={"actions": actions},
                partial=True,
                context={
                    **self.get_serializer_context(),
                    "live_secrets_only": True,
                    "utm_defaults_apply": True,
                    "_hogflow_template_cache": template_cache,
                },
            )
            serializer.is_valid(raise_exception=True)
            return serializer.validated_data

        result = apply_email_utm_defaults(
            team_id=self.team_id,
            user_id=self._actor_id(),
            hog_flow_id=flow.id,
            defaults=defaults,
            enable_where_off=enable_where_off,
            validate_live=validate_live,
            template_cache=template_cache,
        )
        if result is None:
            return None
        # The bulk apply needs only the identity and timestamps, so it skips the full workflow read.
        current = result.write.current
        edits.append(
            (
                str(flow.id),
                _edited_at(
                    cast(datetime, current["updated_at"]), cast(Optional[datetime], current["draft_updated_at"])
                ),
            )
        )
        try:
            self._log_activity(
                flow.id,
                cast(Optional[str], current["name"]),
                "updated",
                previous=result.write.previous,
                current=current,
            )
        except Exception as e:
            # The write already committed, so it still counts as updated.
            logger.exception("utm_defaults_apply_side_effect_failed", hog_flow_id=str(flow.id))
            capture_exception(e)
        return result

    def _publish_utm_defaults_edits(self, edits: EditedWorkflows) -> None:
        try:
            publish_resources_edited(
                team=self.team,
                resource_type="HogFlow",
                edits=edits,
                actor_user_id=getattr(self.request.user, "id", None),
                ac_resource_type=self.scope_object,
            )
        except Exception as e:
            # The writes already committed, so a failed signal only means open builders do not refresh.
            logger.exception("utm_defaults_apply_publish_failed")
            capture_exception(e)

    def _report_utm_defaults_applied(self, result: dict[str, int], enable_where_off: bool) -> None:
        try:
            report_user_action(
                self.request.user,
                "workflow utm defaults applied",
                {**result, "enable_where_off": enable_where_off, "team_id": str(self.team_id)},
                team=self.team,
                request=self.request,
            )
        except Exception as e:
            logger.warning(
                "Failed to capture workflow usage event", event="workflow utm defaults applied", error=str(e)
            )

    @extend_schema(request=BlastRadiusRequestSerializer, responses=BlastRadiusSerializer, extensions=_BROADCAST_DOCS)
    @action(methods=["POST"], detail=False)
    def user_blast_radius(self, request: Request, **kwargs: object) -> Response:
        # detail=False, so there's no workflow object for AccessControlPermission to check — it falls back to
        # "has access to any one workflow" (has_any_specific_access_for_resource). That's too weak for a
        # project-wide person/group count: require resource-level workflow access so an object-level grant on
        # a single workflow can't be used as a project-wide audience oracle.
        if not authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.VIEW
        ):
            raise exceptions.PermissionDenied("You do not have access to workflows.")

        param_serializer = BlastRadiusRequestSerializer(data=request.data)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        filters = params["filters"]
        group_type_index = params.get("group_type_index")
        dedupe_key = params.get("dedupe_key")

        if is_account_audience(filters):
            # Account audiences never touch person data or flag conditions; the parse inside
            # the count rejects anything but account filters. Sizing the audience reads account
            # data, so it requires the same access the audience editor requires.
            if not authorization.check(
                resource=Resource(type=ResourceType.ACCOUNT, project_id=self.team_id), action=Action.VIEW
            ):
                raise exceptions.PermissionDenied("You do not have access to customer analytics accounts.")
            size = get_account_audience_size(
                team_id=self.team_id,
                filters=filters,
                sends_email=params["sends_email"],
                email_rate_limit=params.get("email_sending_rate_limit"),
            )
            return Response(
                BlastRadiusSerializer(
                    {
                        "affected": size.affected,
                        "total": size.total,
                        "limit": size.limit,
                        "dedupe_key": None,
                        "confirm_token": mint_audience_confirm_token(self.team_id, filters, None, None),
                        "rate_limited": size.rate_limited,
                    }
                ).data
            )

        reject_unusable_audience_conditions(self.team, filters)

        size = get_audience_size(
            team_id=self.team_id,
            filters=filters,
            group_type_index=group_type_index,
            dedupe_key=dedupe_key,
            sends_email=params["sends_email"],
            email_rate_limit=params.get("email_sending_rate_limit"),
            use_cached_counts=not params["refresh"],
            user=cast(Optional[User], request.user),
        )
        # The cohort API denies a scoped token without cohort:read, so this response withholds the
        # cohort's name and build state from it too.
        token_scopes = get_authenticator_scopes(request.successful_authenticator)
        reads_cohorts = token_scopes is None or bool({"*", "cohort:read", "cohort:write"} & set(token_scopes))
        realtime_cohort = size.realtime_cohort if reads_cohorts else None
        return Response(
            BlastRadiusSerializer(
                {
                    "affected": size.affected,
                    "total": size.total,
                    "limit": size.limit,
                    "dedupe_key": size.dedupe_key,
                    "confirm_token": mint_audience_confirm_token(
                        self.team_id, filters, group_type_index, size.dedupe_key
                    ),
                    "skipped_test_account_filters": size.skipped_test_account_filters,
                    "realtime_cohort": (
                        {
                            "id": realtime_cohort.id,
                            "name": realtime_cohort.name,
                            "state": realtime_cohort.state,
                            "percent_complete": realtime_cohort.percent_complete,
                        }
                        if realtime_cohort
                        else None
                    ),
                    "realtime_cohort_with_other_conditions": (
                        {
                            "id": size.realtime_cohort_with_other_conditions.id,
                            "name": size.realtime_cohort_with_other_conditions.name,
                        }
                        if size.realtime_cohort_with_other_conditions
                        else None
                    ),
                    "rate_limited": size.rate_limited,
                }
            ).data
        )

    @extend_schema(
        operation_id="hog_flows_invocation_results_retrieve",
        parameters=[HogInvocationResultsRequestSerializer],
        responses=HogInvocationResultSerializer(many=True),
    )
    @action(detail=True, methods=["GET"], pagination_class=None, filter_backends=[])
    def invocation_results(self, request: Request, *args, **kwargs):
        obj = self._workflow_ref()
        tag_invocation_results_query(self.function_kind)

        param_serializer = HogInvocationResultsRequestSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        after_date = None
        before_date = None
        if params.get("after"):
            after_date, _, _ = relative_date_parse_with_delta_mapping(params["after"], self.team.timezone_info)
        if params.get("before"):
            before_date, _, _ = relative_date_parse_with_delta_mapping(params["before"], self.team.timezone_info)

        data = fetch_hog_invocation_results(
            team_id=self.team_id,
            function_kind=self.function_kind,
            function_id=str(obj.id),
            limit=params["limit"],
            status=params["status"].split(",") if params.get("status") else None,
            distinct_id=params.get("distinct_id"),
            error_message_contains=params.get("error_message_contains"),
            after=after_date,
            before=before_date,
        )
        return Response(HogInvocationResultSerializer(data, many=True).data)

    @extend_schema(
        operation_id="hog_flows_invocation_results_count_retrieve",
        parameters=[HogInvocationResultsFiltersSerializer],
        responses=HogInvocationResultsCountSerializer,
    )
    @action(detail=True, methods=["GET"], pagination_class=None, filter_backends=[])
    def invocation_results_count(self, request: Request, *args, **kwargs):
        """
        Count invocations matching the same filters as the list endpoint,
        without its 500-row cap.
        """
        obj = self._workflow_ref()
        tag_invocation_results_query(self.function_kind)

        param_serializer = HogInvocationResultsFiltersSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        after_date = None
        before_date = None
        if params.get("after"):
            after_date, _, _ = relative_date_parse_with_delta_mapping(params["after"], self.team.timezone_info)
        if params.get("before"):
            before_date, _, _ = relative_date_parse_with_delta_mapping(params["before"], self.team.timezone_info)

        count = fetch_hog_invocation_results_count(
            team_id=self.team_id,
            function_kind=self.function_kind,
            function_id=str(obj.id),
            status=params["status"].split(",") if params.get("status") else None,
            distinct_id=params.get("distinct_id"),
            error_message_contains=params.get("error_message_contains"),
            after=after_date,
            before=before_date,
        )
        return Response(HogInvocationResultsCountSerializer({"count": count}).data)

    @extend_schema(
        operation_id="hog_flows_invocation_result_retrieve",
        parameters=[OpenApiParameter("invocation_id", str, OpenApiParameter.PATH)],
        responses=HogInvocationResultDetailSerializer,
    )
    @action(
        detail=True,
        methods=["GET"],
        url_path="invocation_results/(?P<invocation_id>[^/.]+)",
        filter_backends=[],
    )
    def invocation_result(self, request: Request, *args, **kwargs):
        obj = self._workflow_ref()
        tag_invocation_results_query(self.function_kind)

        data = fetch_hog_invocation_result(
            team_id=self.team_id,
            function_kind=self.function_kind,
            function_id=str(obj.id),
            invocation_id=kwargs["invocation_id"],
        )
        if data is None:
            raise exceptions.NotFound("Invocation not found.")
        return Response(HogInvocationResultDetailSerializer(data).data)

    @extend_schema(
        operation_id="hog_flows_assets_retrieve",
        parameters=[MessageAssetsRequestSerializer],
        responses=MessageAssetSerializer(many=True),
    )
    @action(detail=True, methods=["GET"], pagination_class=None, filter_backends=[])
    def assets(self, request: Request, *args, **kwargs):
        obj = self._workflow_ref()
        tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)

        param_serializer = MessageAssetsRequestSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        after_date, _, _ = relative_date_parse_with_delta_mapping(params["after"], self.team.timezone_info)
        before_date = None
        if params.get("before"):
            before_date, _, _ = relative_date_parse_with_delta_mapping(params["before"], self.team.timezone_info)

        data = fetch_message_assets(
            team_id=self.team_id,
            function_kind=self.function_kind,
            function_id=str(obj.id),
            limit=params["limit"],
            offset=params["offset"],
            parent_run_id=params.get("parent_run_id"),
            action_id=params.get("action_id"),
            invocation_id=params.get("invocation_id"),
            distinct_id=params.get("distinct_id"),
            search=params.get("search"),
            after=after_date,
            before=before_date,
        )
        enriched = [dataclasses.replace(row, function_name=obj.name or "") for row in data]
        return Response(MessageAssetSerializer(enriched, many=True).data)

    @extend_schema(
        operation_id="hog_flows_asset_content_retrieve",
        parameters=[MessageAssetContentRequestSerializer],
        responses={(200, "text/html"): OpenApiTypes.STR},
    )
    @action(detail=True, methods=["GET"], url_path="assets/content", pagination_class=None, filter_backends=[])
    def asset_content(self, request: Request, *args, **kwargs):
        # Ownership-check the HogFlow first so other teams' assets can't be probed.
        obj = self._workflow_ref()

        param_serializer = MessageAssetContentRequestSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)

        html = fetch_message_asset_html(
            team_id=self.team_id,
            function_kind=self.function_kind,
            function_id=str(obj.id),
            invocation_id=params["invocation_id"],
            action_id=params.get("action_id", ""),
        )
        if html is None:
            raise exceptions.NotFound("Asset content is no longer available.")
        response = HttpResponse(html, content_type="text/html; charset=utf-8")
        # Enforce sandboxing at the response layer so direct navigation to the asset URL
        # (bypassing the iframe with `sandbox=""` on the frontend) still can't execute
        # scripts or make same-origin requests as the viewer. `sandbox` (no allow-list)
        # is the most restrictive CSP mode; the other directives are defense-in-depth.
        response["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; img-src https: data:; style-src 'unsafe-inline'"
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Referrer-Policy"] = "no-referrer"
        return response

    @extend_schema(
        operation_id="hog_flows_metrics_global_retrieve",
        parameters=[WorkflowGlobalStatsRequestSerializer],
        responses=WorkflowStatsRowSerializer(many=True),
    )
    @action(detail=False, methods=["GET"], pagination_class=None, filter_backends=[], url_path="metrics/global")
    def metrics_global(self, request: Request, *args: object, **kwargs: object) -> Response:
        param_serializer = WorkflowGlobalStatsRequestSerializer(data=request.query_params)
        param_serializer.is_valid(raise_exception=True)
        params = param_serializer.validated_data

        tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)

        after_date, _, _ = relative_date_parse_with_delta_mapping(params["after"], self.team.timezone_info)
        before_date = None
        if params.get("before"):
            before_date, _, _ = relative_date_parse_with_delta_mapping(params["before"], self.team.timezone_info)

        totals = fetch_app_metric_totals_by_source(
            team_id=self.team_id,
            app_source=self.app_source,
            after=after_date,
            before=before_date,
        )
        # The ClickHouse query is only team-scoped, so intersect with the workflows the caller can
        # actually see. Keeps the aggregate consistent with workflows-list/-get access control (hog
        # flows aren't an access-control resource today, so this is a no-op now but won't silently
        # become a bypass if they become one), and drops orphaned metrics for since-deleted workflows.
        accessible_ids = {
            str(pk)
            for pk in filter_visible_project_objects(
                self.get_queryset(), team_id=self.team_id, include_all_if_admin=False
            ).values_list("id", flat=True)
        }
        rows: list[dict[str, object]] = [
            {
                "workflow_id": workflow_id,
                "succeeded": counts.get("succeeded", 0),
                "failed": counts.get("failed", 0),
            }
            for workflow_id, counts in totals.items()
            if workflow_id in accessible_ids
        ]
        # Surface the most-failing workflows first — this is the at-a-glance triage view.
        rows.sort(key=lambda row: cast(int, row["failed"]), reverse=True)
        return Response(WorkflowStatsRowSerializer(rows, many=True).data)

    @action(methods=["POST"], detail=False)
    def bulk_delete(self, request: Request, **kwargs: object) -> Response:
        ids = request.data.get("ids", [])
        if not ids or not isinstance(ids, list):
            return Response({"error": "A non-empty list of 'ids' is required"}, status=400)

        try:
            validated_ids = [uuid_mod.UUID(str(id)) for id in ids]
        except ValueError:
            return Response({"error": "One or more IDs are not valid UUIDs"}, status=400)

        deleted = bulk_delete_archived_workflows(
            team_id=self.team_id,
            workflow_ids=validated_ids,
            subject=Subject(user_id=request.user.pk),
            actor=self._activity_actor(),
        )
        # Usage events fire only after the delete commits.
        for flow_id, name in deleted:
            self._report_workflow_action(
                "hog_flow_deleted", _DeletedWorkflow(id=flow_id, name=name), {"via": "bulk_delete"}
            )

        deleted_count = len(deleted)
        return Response({"deleted": deleted_count})

    # Cap the per-workflow breakdown to bound the response; worst-first sorting means the cut
    # tail is the healthiest workflows, and search reaches past the cap.
    WORKFLOW_REPUTATION_LIMIT = 50
    # Window for the on-the-fly rates. 30 days matches how the industry quotes bounce/complaint
    # thresholds (e.g. "0.1% complaints per 30 days").
    REPUTATION_WINDOW_DAYS = 30

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "search",
                str,
                OpenApiParameter.QUERY,
                description=(
                    "Case-insensitive workflow name filter. Applied before the worst-50 cap, so it "
                    "finds workflows the unfiltered response cuts off."
                ),
            )
        ],
        responses={200: TeamEmailReputationResponseSerializer},
    )
    @action(detail=False, methods=["GET"], pagination_class=None, filter_backends=[], url_path="reputation")
    def team_reputation(self, request: Request, **kwargs) -> Response:
        """
        Bounce/complaint rates for this project's workflow email over the last 30 days, computed on
        the fly from app metrics (a project-wide aggregate plus per-workflow rows, worst first,
        capped), together with the authoritative AWS SES tenant verdict — sending status and open
        reputation findings. Our rates are the per-workflow diagnosis; AWS judges and enforces.
        """
        tag_queries(product=ProductKey.WORKFLOWS, feature=Feature.QUERY)

        # The project-wide aggregate pools ALL workflows' email (that's its point), so it can't be
        # filtered per object grant — only members with project-wide workflow read access get it.
        # Members holding just object-level grants still get their (filtered) per-workflow rows.
        can_read_all_workflows = authorization.check(
            resource=Resource(type=ResourceType.HOG_FLOW, project_id=self.team_id), action=Action.VIEW
        )

        totals_by_source = fetch_email_totals_by_source(self.team_id, self.REPUTATION_WINDOW_DAYS)

        # email_blocked is how SES complaint events are recorded (see the plugin server's SES
        # webhook handler), hence "complained".
        team_sent = sum(counts.get("email_sent", 0) for counts in totals_by_source.values())
        team_bounced = sum(counts.get("email_bounced_hard", 0) for counts in totals_by_source.values())
        team_complained = sum(counts.get("email_blocked", 0) for counts in totals_by_source.values())
        reputation = (
            _email_sending_rates(team_sent, team_bounced, team_complained)
            if can_read_all_workflows and team_sent > 0
            else None
        )

        # Mirror metrics_global: only surface workflows the caller can see, so reputation doesn't
        # leak names/volumes of access-controlled workflows the list endpoint hides.
        team_queryset = self.get_queryset()
        accessible_ids = {
            str(flow_id)
            for flow_id in filter_visible_project_objects(
                team_queryset, team_id=self.team_id, include_all_if_admin=False
            ).values_list("id", flat=True)
        }

        # Sources matching neither a workflow nor a batch job (deleted workflows, non-UUID ids)
        # still count toward the team aggregate above. Unnamed flows come back as "" to keep
        # hog_flow_name a plain string in the generated types.
        folded_totals = fold_email_totals(
            team_id=self.team_id, totals_by_source=totals_by_source, flow_ids=accessible_ids
        )
        counts_by_flow = folded_totals.counts_by_flow
        names_by_flow_id = folded_totals.names_by_flow_id
        # Server-side by necessity: the response is capped to the worst 50 workflows, so filtering
        # client-side could never find a healthy workflow beyond the cap.
        search = (request.query_params.get("search") or "").strip().lower()
        workflow_rows: list[dict[str, Any]] = [
            {
                "hog_flow_id": flow_id,
                "hog_flow_name": names_by_flow_id[flow_id],
                **_email_sending_rates(counts.sent, counts.bounced_hard, counts.complained),
            }
            for flow_id, counts in counts_by_flow.items()
            if flow_id in accessible_ids
            and counts.sent > 0
            and (not search or search in names_by_flow_id[flow_id].lower())
        ]
        # Complaint rate breaks ties first: it's the more dangerous SES signal, with thresholds
        # ~20x lower than bounce.
        workflow_rows.sort(key=lambda row: (-row["complaint_rate"], -row["bounce_rate"], -row["emails_sent"]))
        workflow_rows = workflow_rows[: self.WORKFLOW_REPUTATION_LIMIT]

        # Whether we paused each row's sending ourselves. Without it this tab reports only AWS's
        # verdict, so a workflow we paused for complaints can read as healthy here, which is the
        # wrong thing to show while someone is working out why their email stopped. Read after the
        # cap so it stays one small lookup.
        pause_state = {
            str(flow_id): (paused_at, reason)
            for flow_id, paused_at, reason in team_queryset.filter(
                id__in=[row["hog_flow_id"] for row in workflow_rows]
            ).values_list("id", "email_sending_paused_at", "email_sending_paused_reason")
        }
        for row in workflow_rows:
            paused_at, reason = pause_state.get(row["hog_flow_id"], (None, ""))
            row["email_sending_paused"] = paused_at is not None
            row["email_sending_paused_at"] = paused_at
            row["email_sending_paused_reason"] = reason if paused_at is not None else ""

        # Shown to every project member regardless of per-object grants: a suspension stops
        # everyone's email, so hiding it would just leave silent send failures unexplained.
        suspension = get_email_sending_state(self.team_id)
        suspended_at = suspension.suspended_at if suspension else None
        suspension_reason = suspension.suspension_reason if suspension else ""

        # Same project-wide gate as `reputation`: the breakdown pools every workflow's email for a
        # sending domain, so object-level grants alone don't earn it.
        isp_domains = (
            _isp_domains(self.team, self.user_access_control.user.pk)
            if can_read_all_workflows
            else IspDomains(readable=(), withheld=(), shared=())
        )

        return Response(
            TeamEmailReputationResponseSerializer(
                {
                    # Same gate as `reputation`: the tenant verdict pools ALL workflows' email,
                    # so members holding only object-level grants don't get it.
                    "aws": fetch_aws_tenant_reputation(self.team_id) if can_read_all_workflows else None,
                    "reputation": reputation,
                    "workflows": workflow_rows,
                    # Same project-wide gate as `reputation`: the breakdown pools every workflow's
                    # email for a sending domain, so object-level grants alone don't earn it.
                    "isps": fetch_isp_metrics(self.team_id, self.REPUTATION_WINDOW_DAYS, list(isp_domains.readable)),
                    "isp_shared_domains": list(isp_domains.shared),
                    "isp_withheld_domains": list(isp_domains.withheld),
                    "email_sending_suspended": suspended_at is not None,
                    "email_sending_suspended_at": suspended_at,
                    "email_sending_suspension_reason": suspension_reason if suspended_at is not None else "",
                    # Same gate again: the allowance is project-wide, so an object-level grant is
                    # not enough to read it.
                    "sending_allowance": team_email_sending_allowance(self.team_id) if can_read_all_workflows else None,
                    # Not project data, so no access gate: it covers every project in the region.
                    "infrastructure": (
                        fetch_email_infrastructure_health(self.REPUTATION_WINDOW_DAYS)
                        if email_infrastructure_health_enabled(self.team)
                        else None
                    ),
                }
            ).data
        )

    @extend_schema(
        operation_id="hog_flows_email_sending_suspension_retrieve",
        responses={200: EmailSendingSuspensionStatusSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        pagination_class=None,
        filter_backends=[],
        url_path="email_sending_suspension",
    )
    def email_sending_suspension(self, request: Request, **kwargs) -> Response:
        """
        Cheap read for the scene-wide suspension banner: single-row `TeamWorkflowsConfig` lookup
        with no reputation computation. Every project member sees this — a suspension stops
        everyone's email, so hiding it would leave silent send failures unexplained.
        """
        suspension = get_email_sending_state(self.team_id)
        suspended_at = suspension.suspended_at if suspension else None
        return Response(
            EmailSendingSuspensionStatusSerializer(
                {
                    "email_sending_suspended": suspended_at is not None,
                    "email_sending_suspended_at": suspended_at,
                    "email_sending_suspension_reason": (
                        suspension.suspension_reason if suspension and suspended_at is not None else ""
                    ),
                }
            ).data
        )

    @extend_schema(
        operation_id="hog_flows_resume_email_sending",
        request=None,
        responses={200: WorkflowEmailPauseStatusSerializer},
    )
    @action(detail=True, methods=["POST"], pagination_class=None, filter_backends=[], url_path="resume_email_sending")
    def resume_email_sending(self, request: Request, **kwargs) -> Response:
        """
        Resume email sending for a workflow PostHog paused automatically.

        Self-serve on purpose. Resuming re-arms the detector rather than exempting the workflow, so
        a workflow that is still generating complaints or hard bounces pauses again within minutes,
        while a customer who has cleaned up their audience does not have to wait on support.
        """
        hog_flow = self._workflow_ref()
        try:
            resumed_at = resume_workflow_email_sending(
                team_id=hog_flow.team_id, hog_flow_id=hog_flow.id, actor=self._activity_actor()
            )
        except StaffPausedError:
            raise exceptions.PermissionDenied(
                "This pause can only be lifted by PostHog. Contact support to get sending re-enabled."
            )
        if resumed_at is None:
            raise exceptions.ValidationError({"detail": "Email sending is not paused for this workflow."})
        return Response(
            WorkflowEmailPauseStatusSerializer(
                {
                    "email_sending_paused": False,
                    "email_sending_paused_at": None,
                    "email_sending_paused_reason": "",
                    "email_sending_resumed_at": resumed_at,
                }
            ).data
        )

    @extend_schema(
        operation_id="hog_flows_broadcast_conversion_candidates_retrieve",
        responses={200: BroadcastConversionCandidatesSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        pagination_class=None,
        filter_backends=[],
        url_path="broadcast_conversion_candidates",
    )
    def broadcast_conversion_candidates(self, request: Request, **kwargs) -> Response:
        """
        List the workflows that could become broadcasts: one email to a batch audience, with nothing the
        broadcast editor would drop. Only workflows the caller may edit are listed.
        """
        # One past the cap tells whether more exist without loading them all.
        candidates = list_broadcast_conversion_candidates(
            team_id=self.team_id,
            subject=None if is_service_auth(request) else Subject(user_id=request.user.pk),
            limit=BROADCAST_CONVERSION_CANDIDATE_LIMIT + 1,
        )
        return Response(
            BroadcastConversionCandidatesSerializer(
                {
                    "has_more": len(candidates) > BROADCAST_CONVERSION_CANDIDATE_LIMIT,
                    "results": candidates[:BROADCAST_CONVERSION_CANDIDATE_LIMIT],
                }
            ).data
        )

    @extend_schema(
        operation_id="hog_flows_convert_to_broadcast",
        request=None,
        responses={200: HogFlowConvertedToBroadcastSerializer},
    )
    @action(detail=True, methods=["POST"], pagination_class=None, filter_backends=[], url_path="convert_to_broadcast")
    def convert_to_broadcast(self, request: Request, **kwargs) -> Response:
        """
        Move a workflow to broadcasts. It keeps its id, runs and metrics, leaves the workflows list and opens
        in the broadcast editor. This cannot be undone.
        """
        hog_flow = self._workflow_ref()
        if not convert_workflow_to_broadcast(
            team_id=hog_flow.team_id, hog_flow_id=hog_flow.id, actor=self._activity_actor()
        ):
            raise exceptions.ValidationError(
                {"detail": "Only a workflow that sends one email to a batch audience can become a broadcast."}
            )
        return Response(
            HogFlowConvertedToBroadcastSerializer(
                {"id": hog_flow.id, "origin_product": HogFlowOriginProduct.BROADCASTS}
            ).data
        )

    @extend_schema(methods=["GET"], responses=HogFlowBatchJobSerializer(many=True), extensions=_BROADCAST_DOCS)
    @extend_schema(
        methods=["POST"],
        request=HogFlowBatchJobSerializer,
        responses=HogFlowBatchJobSerializer,
        extensions=_BROADCAST_DOCS,
    )
    # GET returns a bare list (no pagination) and ignores the viewset's HogFlow filterset; disable both so the
    # generated schema matches the actual response shape.
    @action(detail=True, methods=["GET", "POST"], pagination_class=None, filter_backends=[])
    def batch_jobs(self, request: Request, *args, **kwargs) -> Response:
        try:
            hog_flow = self._workflow_ref()
        except (Http404, exceptions.NotFound):
            # A PermissionDenied from the object-level access check propagates as a 403; only a genuine
            # missing workflow becomes a friendly 404.
            raise exceptions.NotFound(f"Workflow {kwargs.get('pk')} not found")

        if request.method == "POST":
            # A batch run sends real messages, so only fire for an enabled workflow. The scheduler applies the
            # same gate (see internal_process_due_schedules) and the UI disables the manual trigger for non-active
            # workflows; enforce it here too so API/MCP callers can't start a run the consumer would only drop.
            if hog_flow.status != HogFlowState.ACTIVE:
                raise exceptions.ValidationError("Workflow must be active to run a batch. Enable it first.")

            # A batch run is an irreversible mass send: interactive agent surfaces must prove they
            # previewed the audience, because only the blast-radius preview mints this token and it
            # signs the exact filters being dispatched. The web builder has its own confirmation UI,
            # and headless callers (raw API keys, Terraform) are professional surfaces where the
            # two-step would be ceremony with no human to read the count - they stay token-free.
            if get_event_source(request) in AGENT_EVENT_SOURCES:
                self._require_audience_confirm_token(request, hog_flow)
            reject_launch_reading_restricted_properties(
                self.team_id, hog_flow.trigger_filters, cast(User, request.user)
            )

            serializer = HogFlowBatchJobSerializer(data={**request.data, "hog_flow": hog_flow.id})
            if not serializer.is_valid():
                return Response(serializer.errors, status=400)
            audience_cohort = realtime_audience_cohort(self.team.project_id, hog_flow.trigger_filters)
            if audience_cohort is not None and not audience_cohort.can_finish:
                raise exceptions.ValidationError(realtime_cohort_cant_finish_error(audience_cohort))
            self._require_replay_vision_caller_access(request, self._edit_state().actions)

            batch_job_id = UUIDT()

            def log_start() -> None:
                log_workflow_batch_run_activity(
                    actor=self._activity_actor(),
                    workflow_id=hog_flow.id,
                    name=hog_flow.name,
                    activity="batch_run_started",
                    batch_job_id=batch_job_id,
                    filters=hog_flow.trigger_filters,
                )

            try:
                batch_job = create_batch_job(
                    batch_job_id=batch_job_id,
                    team_id=self.team_id,
                    hog_flow_id=hog_flow.id,
                    created_by_id=cast(User, request.user).id,
                    variables=serializer.validated_data.get("variables", {}),
                    status=serializer.validated_data.get("status"),
                    # The consumer fans out to the trigger's stored filters, so snapshot those on the job -
                    # caller-supplied filters are never what actually runs.
                    filters=hog_flow.trigger_filters,
                )
            except BroadcastLocked:
                raise SentBroadcastLockedError()
            except Exception as error:
                # Saving dispatches the run, and a dispatch that times out after the plugin server queued it
                # raises here while the run still sends.
                if batch_run_may_send_after_failed_dispatch(
                    team_id=self.team_id, hog_flow_id=hog_flow.id, batch_job_id=batch_job_id, dispatch_error=error
                ):
                    log_start()
                raise
            log_start()
            self._report_workflow_action("hog_flow_batch_job_created", hog_flow, {"batch_job_id": str(batch_job.id)})
            return Response(HogFlowBatchJobSerializer(batch_job).data)
        else:
            batch_jobs = list_batch_jobs(team_id=self.team_id, hog_flow_id=hog_flow.id)
            serializer = HogFlowBatchJobSerializer(batch_jobs, many=True)
            return Response(serializer.data)

    @extend_schema(
        request=None,
        parameters=[
            OpenApiParameter(
                "batch_job_id",
                OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="ID of the batch run to stop.",
            ),
        ],
        responses={200: HogFlowBatchJobCancelResponseSerializer},
        extensions=_BROADCAST_DOCS,
    )
    @action(detail=True, methods=["POST"], url_path="batch_jobs/(?P<batch_job_id>[^/.]+)/cancel")
    def cancel_batch_job(self, request: Request, *args, **kwargs) -> Response:
        """
        Stop a batch run: no more of its audience is enrolled, and every run of it
        still in flight is canceled.

        Stopping is asynchronous: runs are flagged here, then terminated by the
        workflow workers. Steps that already executed, like sent messages, are not
        undone. Already-finished batch runs are left untouched.
        """
        hog_flow = self._workflow_ref()

        try:
            batch_job = get_batch_job(
                team_id=self.team_id, hog_flow_id=hog_flow.id, batch_job_id=kwargs["batch_job_id"]
            )
        except WorkflowBatchJobNotFound:
            # An id that is not a parseable UUID lands here too, as a 404 rather than a 500
            # reported to error tracking.
            raise exceptions.NotFound("Batch job not found")

        non_terminal = {
            HogFlowBatchJobState.WAITING,
            HogFlowBatchJobState.QUEUED,
            HogFlowBatchJobState.ACTIVE,
        }
        if batch_job.status not in non_terminal:
            return Response({"status": batch_job.status, "marked": 0, "remaining": 0, "done": True})
        # One CDP call flags a bounded chunk of rows; a large batch needs several. Same
        # shape as cancel_invocations — `done: false` after the cap tells the caller to
        # request again for the rest.
        data: dict = {"marked": 0, "remaining": 0, "done": False}
        for _ in range(5):
            res = cancel_hog_flow_batch_job(
                team_id=self.team_id, hog_flow_id=str(hog_flow.id), batch_job_id=str(batch_job.id)
            )
            if res.status_code != 200:
                raise exceptions.APIException(detail=res.text, code="cancel_failed")
            page = res.json()
            data = {
                "marked": data["marked"] + page.get("marked", 0),
                "remaining": page.get("remaining", 0),
                "done": page.get("done", False),
            }
            if data["done"]:
                break

        # Conditional so a completion that landed mid-cancel wins over the flip; the
        # resolver's own terminal write absorbs the reverse race.
        if data["done"] and set_batch_job_status(
            team_id=self.team_id,
            batch_job_id=batch_job.id,
            status=HogFlowBatchJobState.CANCELLED,
            from_statuses=non_terminal,
        ):
            log_workflow_batch_run_activity(
                actor=self._activity_actor(),
                workflow_id=hog_flow.id,
                name=hog_flow.name,
                activity="batch_run_stopped",
                batch_job_id=batch_job.id,
                filters=batch_job.filters,
            )

        batch_job = get_batch_job(team_id=self.team_id, hog_flow_id=hog_flow.id, batch_job_id=str(batch_job.id))
        self._report_workflow_action(
            "hog_flow_batch_job_cancel_requested",
            hog_flow,
            {"batch_job_id": str(batch_job.id), "marked": data["marked"], "done": data["done"]},
        )
        return Response({"status": batch_job.status, **data})

    @extend_schema(methods=["GET"], responses=HogFlowScheduleSerializer(many=True), extensions=_BROADCAST_DOCS)
    @extend_schema(
        methods=["POST"],
        request=HogFlowScheduleSerializer,
        responses=HogFlowScheduleSerializer,
        extensions=_BROADCAST_DOCS,
    )
    # GET returns a bare list (no pagination) and ignores the viewset's HogFlow filterset; disable both so the
    # generated schema matches the actual response shape.
    @action(detail=True, methods=["GET", "POST"], pagination_class=None, filter_backends=[])
    def schedules(self, request: Request, *args, **kwargs) -> Response:
        hog_flow = self._workflow_ref()

        if request.method == "POST":
            # A schedule on a batch trigger is a recurring batch dispatch - without this, an agent
            # could sidestep the batch_jobs token gate by scheduling the send instead. Same scoping:
            # the web builder keeps its own confirm UI, headless callers stay token-free. A schedule
            # trigger runs once per firing with no person audience, so there is nothing to size.
            if get_event_source(request) in AGENT_EVENT_SOURCES and trigger_has_audience(
                {"type": hog_flow.trigger_type}
            ):
                # A draft's trigger can still be edited after the audience was sized, so a schedule
                # staged on a draft could fire on a broadened audience once enabled. Same rule the
                # MCP tool enforces, applied at the API boundary.
                if hog_flow.status != HogFlowState.ACTIVE:
                    raise exceptions.ValidationError(
                        "Workflow must be active before scheduling - a draft's audience can still be "
                        "edited after previewing. Enable it with workflows-enable, then preview and "
                        "schedule."
                    )
                self._require_audience_confirm_token(request, hog_flow)
            if trigger_has_audience({"type": hog_flow.trigger_type}):
                reject_launch_reading_restricted_properties(
                    self.team_id, hog_flow.trigger_filters, cast(User, request.user)
                )

            serializer = HogFlowScheduleSerializer(data=request.data, context=self.get_serializer_context())
            serializer.is_valid(raise_exception=True)
            self._require_replay_vision_caller_access(request, self._edit_state().actions)
            try:
                schedule = create_schedule(
                    team_id=self.team_id, hog_flow_id=hog_flow.id, fields=serializer.validated_data
                )
            except BroadcastLocked:
                raise SentBroadcastLockedError()
            self._log_schedule_activity(hog_flow, before=None, after=schedule)
            self._report_workflow_action("hog_flow_schedule_created", hog_flow, {"schedule_id": str(schedule.id)})
            return Response(HogFlowScheduleSerializer(schedule).data, status=201)

        schedules = list_schedules(team_id=self.team_id, hog_flow_id=hog_flow.id)
        serializer = HogFlowScheduleSerializer(schedules, many=True)
        return Response(serializer.data)

    @extend_schema(
        methods=["PATCH"],
        request=HogFlowScheduleSerializer,
        responses=HogFlowScheduleSerializer,
        parameters=[OpenApiParameter("schedule_id", str, OpenApiParameter.PATH)],
        extensions=_BROADCAST_DOCS,
    )
    @extend_schema(
        methods=["DELETE"],
        responses={204: None},
        parameters=[OpenApiParameter("schedule_id", str, OpenApiParameter.PATH)],
        extensions=_BROADCAST_DOCS,
    )
    @action(detail=True, methods=["PATCH", "DELETE"], url_path="schedules/(?P<schedule_id>[^/.]+)")
    def schedule_detail(self, request: Request, schedule_id: str, *args, **kwargs) -> Response:
        hog_flow = self._workflow_ref()
        try:
            schedule = get_schedule(team_id=self.team_id, hog_flow_id=hog_flow.id, schedule_id=schedule_id)
        except WorkflowScheduleNotFound:
            raise exceptions.NotFound("Schedule not found")

        if request.method == "DELETE":
            schedule_id_str = str(schedule.id)
            delete_schedule(team_id=self.team_id, hog_flow_id=hog_flow.id, schedule_id=schedule.id)
            self._log_schedule_activity(hog_flow, before=schedule, after=None)
            self._report_workflow_action("hog_flow_schedule_deleted", hog_flow, {"schedule_id": schedule_id_str})
            return Response(status=204)

        serializer = HogFlowScheduleSerializer(
            schedule, data=request.data, partial=True, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        if "variables" in serializer.validated_data:
            self._require_replay_vision_caller_access(request, self._edit_state().actions)
        previous = schedule
        try:
            schedule = update_schedule(
                team_id=self.team_id,
                hog_flow_id=hog_flow.id,
                schedule_id=schedule.id,
                fields=serializer.validated_data,
            )
        except BroadcastLocked:
            raise SentBroadcastLockedError()
        self._log_schedule_activity(hog_flow, before=previous, after=schedule)
        self._report_workflow_action("hog_flow_schedule_updated", hog_flow, {"schedule_id": str(schedule.id)})
        return Response(HogFlowScheduleSerializer(schedule).data)

    @extend_schema(
        request=HogFlowRunRequestSerializer,
        responses={
            200: HogFlowRunResponseSerializer,
            409: OpenApiResponse(description="A run with this Idempotency-Key is already in progress."),
        },
    )
    @action(detail=True, methods=["POST"])
    def run(self, request: Request, *args, **kwargs) -> Response:
        """
        Run a workflow with a `schedule` or `manual` trigger now, once.

        A schedule-triggered workflow runs outside its regular schedule. A manually triggered
        workflow runs for the calling user, as the trigger button in the editor does. Other
        triggers have their own entry points (`batch_jobs`, the public webhook URL) with
        trigger-specific guardrails this endpoint doesn't replicate. Requires the workflow to be
        active, same gate the scheduler itself applies in `internal_process_due_schedules`.

        Send an `Idempotency-Key` header to dedupe retries (a double-click, or a client retry
        after a timed-out request): a repeat with the same key returns the first call's result
        instead of firing a second AI task. Without the header, every call fires a new run.
        """
        hog_flow = self._workflow_ref()

        if hog_flow.status != HogFlowState.ACTIVE:
            raise exceptions.ValidationError("Workflow must be active to run. Enable it first.")

        trigger_type = hog_flow.trigger_type
        if trigger_type not in ("schedule", "manual"):
            raise exceptions.ValidationError(
                f"Only workflows with a 'schedule' or 'manual' trigger can be run this way (this one has '{trigger_type}')."
            )
        # A manual run's event belongs to the user who started it, so a caller without an email
        # (a service credential) has no person to run it for.
        user_email = getattr(request.user, "email", None)
        if trigger_type == "manual" and not user_email:
            raise exceptions.ValidationError("A manual trigger runs for a user. Call this endpoint as a user.")
        if trigger_type == "manual" and not WORKFLOWS_MANUAL_RUN_JWT_PURPOSE.enabled():
            return Response(
                {
                    "detail": "Manual triggers are not set up on this PostHog instance. "
                    "An admin needs to set WORKFLOWS_CANCEL_JWT_SECRET on the web and plugin servers."
                },
                status=503,
            )

        serializer = HogFlowRunRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self._require_replay_vision_caller_access(request, self._edit_state().actions)

        variables = cast(dict[str, object], {var.get("key"): var.get("default") for var in hog_flow.variables or []})
        variables.update(serializer.validated_data["variables"])
        if len(json.dumps(variables)) > HOG_FLOW_VARIABLES_MAX_BYTES:
            raise exceptions.ValidationError("Total size of variable overrides must be less than 5KB")

        idempotency_key = request.headers.get("Idempotency-Key")
        cache_key = (
            _hog_flow_run_idempotency_cache_key(self.team_id, str(hog_flow.id), idempotency_key)
            if idempotency_key
            else None
        )
        if cache_key:
            reserved = cache.add(
                cache_key, HOG_FLOW_RUN_IDEMPOTENCY_IN_PROGRESS, timeout=HOG_FLOW_RUN_IDEMPOTENCY_TTL_SECONDS
            )
            if not reserved:
                cached_result = cache.get(cache_key)
                if cached_result == HOG_FLOW_RUN_IDEMPOTENCY_IN_PROGRESS:
                    return Response({"detail": "A run with this Idempotency-Key is already in progress."}, status=409)
                return Response(HogFlowRunResponseSerializer(cached_result).data)

        try:
            if trigger_type == "manual":
                response = create_hog_flow_manual_invocation(
                    team_id=self.team_id,
                    hog_flow_id=str(hog_flow.id),
                    user_id=cast(str, user_email),
                    variables=variables,
                )
            else:
                response = create_hog_flow_scheduled_invocation(
                    team_id=self.team_id, hog_flow_id=str(hog_flow.id), variables=variables
                )
        except requests.exceptions.ReadTimeout:
            # CDP already had the request when the timeout fired, so it may already have
            # queued the invocation — unlike a connection failure below, nothing here rules
            # that out. Keep the reservation in place instead of releasing it: a retry with
            # the same key gets a 409 rather than risking a second invocation for a run that
            # already fired. The reservation still expires on its own TTL if CDP never processed it.
            logger.exception(
                "CDP did not respond in time for hog flow run", hog_flow_id=str(hog_flow.id), team_id=self.team_id
            )
            return Response(
                {"detail": "The workflow engine did not respond in time. Wait before retrying with the same key."},
                status=504,
            )
        except requests.RequestException:
            if cache_key:
                cache.delete(cache_key)
            logger.exception("Failed to reach CDP for hog flow run", hog_flow_id=str(hog_flow.id), team_id=self.team_id)
            return Response({"detail": "Could not reach the workflow engine. Try again."}, status=502)

        if response.status_code != 200:
            if cache_key:
                cache.delete(cache_key)
            if trigger_type == "manual":
                return _manual_run_refusal(response)
            return Response({"detail": _cdp_error_detail(response)}, status=response.status_code)

        result = response.json()
        if cache_key:
            cache.set(cache_key, result, timeout=HOG_FLOW_RUN_IDEMPOTENCY_TTL_SECONDS)

        self._report_workflow_action("hog_flow_run_now", hog_flow, {"trigger_type": trigger_type})
        return Response(HogFlowRunResponseSerializer(result).data)


def _cdp_error_detail(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    return body["error"] if isinstance(body, dict) and isinstance(body.get("error"), str) else response.text


def _manual_run_refusal(response: requests.Response) -> Response:
    """Turn CDP's refusal of a manual run into a message for the editor's toast."""
    detail = _cdp_error_detail(response)
    if response.status_code == 429:
        return Response(
            {"detail": "This workflow was disabled after too many failed or slow runs. Check its logs."}, status=429
        )
    # A 401 or 403 here is a fault between Django and CDP, not the user's. Passed through, the
    # frontend would read it as an expired session.
    if response.status_code in (401, 403):
        return Response(
            {"detail": "The workflow engine refused the call. Try again, and contact support if it keeps happening."},
            status=502,
        )
    if response.status_code >= 500:
        return Response({"detail": detail}, status=502)
    return Response({"detail": detail}, status=response.status_code)


class InternalHogFlowViewSet(TeamAndOrgViewSetMixin, LogEntryMixin, AppMetricsMixin, viewsets.ModelViewSet):
    """
    Internal endpoints for Node.js services to query user blast radius.
    These endpoints require Bearer token authentication via INTERNAL_API_SECRET and are not exposed to Contour ingress
    """

    scope_object = "INTERNAL"
    serializer_class = _FallbackSerializer
    authentication_classes = [InternalAPIAuthentication]

    # Internal service-to-service endpoints (authenticated with INTERNAL_API_SECRET)
    def internal_user_blast_radius(self, request: Request, team_id: str) -> Response:
        """
        Internal endpoint for Node.js services to query user blast radius.
        Requires Bearer token authentication via INTERNAL_API_SECRET.
        """

        if request.method != "POST":
            return Response({"error": "Method not allowed"}, status=405)

        try:
            team = Team.objects.get(id=int(team_id))
        except (Team.DoesNotExist, ValueError):
            return Response({"error": "Team not found"}, status=404)

        if "filters" not in request.data:
            return Response({"error": "Missing filters for which to get blast radius"}, status=400)

        filters = request.data.get("filters", {})
        group_type_index = request.data.get("group_type_index", None)

        try:
            reject_unusable_audience_conditions(team, filters)
            result = get_audience_size(
                team_id=team.id,
                filters=filters,
                group_type_index=group_type_index,
                dedupe_key=None,
                sends_email=bool(request.data.get("sends_email", True)),
            )
            return Response(
                BlastRadiusSerializer(
                    {
                        "affected": result.affected,
                        "total": result.total,
                        "limit": result.limit,
                        "dedupe_key": None,
                    }
                ).data
            )
        except exceptions.ValidationError as e:
            return Response({"error": _validation_error_message(e)}, status=400)
        except Exception as e:
            logger.exception("Error in internal_user_blast_radius", error=str(e), team_id=team_id)
            return Response({"error": "Internal server error"}, status=500)

    def internal_batch_job_audience_snapshot(self, request: Request, team_id: str, batch_job_id: str) -> Response:
        """
        Internal endpoint for the Node batch resolver: resolve the run's whole audience once, in the
        background. The first call starts it; later calls report its status. The resolver pages the
        stored audience through internal_batch_job_audience_page once the status is ready.
        Requires Bearer token authentication via INTERNAL_API_SECRET.
        """
        if request.method != "POST":
            return Response({"error": "Method not allowed"}, status=405)

        try:
            team = Team.objects.get(id=int(team_id))
        except (Team.DoesNotExist, ValueError):
            return Response({"error": "Team not found"}, status=404)

        dedupe_key = request.data.get("dedupe_key", None)
        if dedupe_key is not None and dedupe_key not in SUPPORTED_DEDUPE_KEYS:
            return Response({"error": f"Unsupported dedupe_key: {dedupe_key}"}, status=400)
        max_audience_size = request.data.get("max_audience_size")
        if not isinstance(max_audience_size, int) or max_audience_size < 1:
            return Response({"error": "max_audience_size must be a positive integer"}, status=400)

        try:
            snapshot = request_audience_snapshot(
                team_id=team.id,
                batch_job_id=batch_job_id,
                dedupe_key=dedupe_key,
                max_audience_size=max_audience_size,
            )
        except WorkflowBatchJobNotFound:
            return Response({"error": "Batch job not found"}, status=404)
        except Exception as e:
            logger.exception("Error in internal_batch_job_audience_snapshot", error=str(e), team_id=team_id)
            return Response({"error": "Internal server error"}, status=500)
        return Response(
            InternalBatchJobAudienceSnapshotSerializer(
                {
                    "status": snapshot.status,
                    "audience_size": snapshot.audience_size,
                    "error": snapshot.error,
                    "skipped_test_account_filters": snapshot.skipped_test_account_filters,
                }
            ).data
        )

    def internal_batch_job_audience_page(self, request: Request, team_id: str, batch_job_id: str) -> Response:
        """
        Internal endpoint for the Node batch resolver: one page of a run's stored audience, cursor-paginated
        in person id order. Requires Bearer token authentication via INTERNAL_API_SECRET.
        """
        if request.method != "POST":
            return Response({"error": "Method not allowed"}, status=405)

        try:
            team = Team.objects.get(id=int(team_id))
        except (Team.DoesNotExist, ValueError):
            return Response({"error": "Team not found"}, status=404)

        cursor = request.data.get("cursor", None)
        try:
            page = get_audience_snapshot_page(team_id=team.id, batch_job_id=batch_job_id, cursor=cursor)
        except ValueError:
            return Response({"error": "cursor and batch_job_id must be UUIDs"}, status=400)
        except Exception as e:
            logger.exception("Error in internal_batch_job_audience_page", error=str(e), team_id=team_id)
            return Response({"error": "Internal server error"}, status=500)
        return Response(
            InternalBlastRadiusPersonsSerializer(
                {
                    "users_affected": page.ids,
                    "cursor": page.ids[-1] if page.ids else None,
                    "has_more": page.has_more,
                }
            ).data
        )

    def internal_account_audience(self, request: Request, team_id: str) -> Response:
        """
        Internal endpoint for the Node batch resolver to page an account audience.
        Requires Bearer token authentication via INTERNAL_API_SECRET.
        """
        if request.method != "POST":
            return Response({"error": "Method not allowed"}, status=405)

        try:
            team = Team.objects.get(id=int(team_id))
        except (Team.DoesNotExist, ValueError):
            return Response({"error": "Team not found"}, status=404)

        filters = request.data.get("filters") or {}
        if not is_account_audience(filters):
            return Response({"error": "Filters must declare audience_type 'accounts'"}, status=400)
        group_type = get_account_group_type_name(team.id)
        if group_type is None:
            return Response({"error": "No customer analytics account group type configured"}, status=400)

        cursor = request.data.get("cursor")
        try:
            page = get_account_audience_ids_page(team_id=team.id, filters=filters, cursor=cursor)
            return Response(
                InternalAccountAudienceSerializer(
                    {
                        "accounts": page.ids,
                        "cursor": page.ids[-1] if page.ids else None,
                        "has_more": page.has_more,
                        "group_type": group_type,
                    }
                ).data
            )
        except exceptions.ValidationError as e:
            return Response({"error": _validation_error_message(e)}, status=400)
        except Exception as e:
            logger.exception("Error in internal_account_audience", error=str(e), team_id=team_id)
            return Response({"error": "Internal server error"}, status=500)

    def internal_process_due_schedules(self, request: Request, **kwargs) -> Response:
        """
        Internal endpoint called by the scheduler service to process due schedules.
        Handles both executing due schedules and initializing next_run_at for new ones.
        """
        try:
            result = process_due_schedules()
            return Response(
                InternalProcessedSchedulesSerializer(
                    {
                        "processed": result.processed,
                        "initialized": result.initialized,
                        "failed": result.failed,
                    }
                ).data
            )
        except Exception as e:
            logger.exception("Error in internal_process_due_schedules", error=str(e))
            return Response({"error": "Internal server error"}, status=500)

    def internal_update_batch_job_status(self, request: Request, team_id: str, batch_job_id: str) -> Response:
        """
        Internal endpoint for the Node-side batch resolver to write the terminal
        status of a HogFlowBatchJob run. Idempotent: if the row is already in a
        terminal status, returns 200 without re-writing — the resolver retries
        this call via cyclotron retry semantics, so safe repeats are required.

        Accepts: { status: "completed" | "failed" }. A completed run can later move to
        failed or partially_failed, once its child runs show errored sends.
        """
        if request.method != "PUT":
            return Response({"error": "Method not allowed"}, status=405)

        try:
            team = Team.objects.get(id=int(team_id))
        except (Team.DoesNotExist, ValueError):
            return Response({"error": "Team not found"}, status=404)

        new_status = request.data.get("status")
        if new_status not in (HogFlowBatchJobState.COMPLETED, HogFlowBatchJobState.FAILED):
            return Response(
                {"error": "status must be one of: completed, failed"},
                status=400,
            )

        try:
            batch_job = get_batch_job(team_id=team.id, batch_job_id=batch_job_id)
        except WorkflowBatchJobNotFound:
            # An unparseable `batch_job_id` lands here too: surface as 404, not 500.
            return Response({"error": "Batch job not found"}, status=404)

        terminal_states = {
            HogFlowBatchJobState.COMPLETED,
            HogFlowBatchJobState.PARTIALLY_FAILED,
            HogFlowBatchJobState.FAILED,
            HogFlowBatchJobState.CANCELLED,
        }
        if batch_job.status in terminal_states:
            # Idempotent no-op: already in a terminal state.
            return Response(
                InternalBatchJobStatusSerializer(
                    {
                        "id": str(batch_job.id),
                        "status": batch_job.status,
                        "no_op": True,
                    }
                ).data
            )

        try:
            if new_status == HogFlowBatchJobState.COMPLETED:
                # The child runs send after completed, so a later check sets failed or partially_failed. It is
                # queued before the write, so the resolver's retry queues it again if queueing fails.
                schedule_batch_run_settle(team_id=team.id, batch_job_id=str(batch_job.id))
            set_batch_job_status(team_id=team.id, batch_job_id=batch_job.id, status=HogFlowBatchJobState(new_status))
            return Response(
                InternalBatchJobStatusSerializer(
                    {
                        "id": str(batch_job.id),
                        "status": new_status,
                        "no_op": False,
                    }
                ).data
            )
        except Exception as e:
            logger.exception(
                "Error in internal_update_batch_job_status",
                error=str(e),
                team_id=team_id,
                batch_job_id=batch_job_id,
            )
            return Response({"error": "Internal server error"}, status=500)
