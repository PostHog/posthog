import os
import gzip
import json
import time
import uuid
import base64
import logging
import dataclasses
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, Optional, TypedDict, Union

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.db.models import Count, Q, Sum

import requests
import structlog
import posthoganalytics
from cachetools import cached
from celery import shared_task
from dateutil import parser
from posthoganalytics.client import Client as PostHogClient
from psycopg import sql
from retry import retry

from posthog import version_requirement
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.cloud_utils import get_cached_instance_license
from posthog.constants import AI_EVENT_NAME_PREFIX, MCP_EVENT_NAME_PREFIX, FlagRequestType
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.llm.billing import AI_COST_MARKUP_PERCENT, POSTHOG_AI_PRODUCTS, POSTHOG_CODE_AI_PRODUCTS
from posthog.llm.gateway_internal_client import (
    AIGatewayNotConfigured,
    AIGatewayRouteNotFound,
    BillingUsageRow,
    get_billing_usage,
)
from posthog.logging.timing import timed_log
from posthog.models import OrganizationMembership, User
from posthog.models.ai_events.sql import TABLE_BASE_NAME as AI_EVENTS_TABLE
from posthog.models.event.new_events_schema import events_read_table, use_new_events_schema
from posthog.models.group_type_mapping import count_group_type_mappings_per_team, get_group_types_for_team
from posthog.models.organization import Organization
from posthog.models.property.util import get_property_string_expr
from posthog.models.team.team import Team
from posthog.models.utils import namedtuplefetchall
from posthog.ph_client import SYNC_SEND_MAX_RETRIES, SYNC_SEND_TIMEOUT_SECONDS, ph_scoped_capture
from posthog.redis import get_celery_broker_client
from posthog.scoping_audit import skip_team_scope_audit
from posthog.settings import CLICKHOUSE_CLUSTER, INSTANCE_TAG
from posthog.tasks.ai_observability_usage_report import LLM_PROMPT_FETCHED_EVENT
from posthog.tasks.report_utils import capture_event
from posthog.tasks.utils import CeleryQueue
from posthog.usage_counters import (
    RECORD_USAGE_UNITS,
    SHADOW_MISSING_ORGS,
    UsageCounterCaller,
    UsageCounterComparison,
    UsageCounterMode,
    UsageCounterReport,
    UsageCounterService,
    UsageRecordTotal,
    UsageRecordTotals,
    validate_usage_record_window,
)
from posthog.utils import DayRange, get_helm_info_env, get_instance_realm, get_instance_region, get_previous_day

from products.ai_observability.backend.facade.limits import get_ai_event_limits
from products.ai_observability.backend.offline_evaluation_billing import get_offline_evaluation_usage
from products.batch_exports.backend.facade import api as batch_exports_api
from products.business_knowledge.backend.facade import api as business_knowledge_api
from products.business_knowledge.backend.facade.contracts import KnowledgeUsageByTeam
from products.cdp.backend.models.hog_functions.hog_function import HogFunction, HogFunctionType
from products.cdp.backend.models.plugin import PluginConfig
from products.dashboards.backend.facade import api as dashboards_api
from products.dashboards.backend.facade.enums import DashboardUsageCount
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.error_tracking.backend.facade import api as error_tracking_api
from products.feature_flags.backend.flag_analytics import USAGE_EVENT_NAMES, billable_feature_flag_requests
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.replay_vision.backend.facade import api as replay_vision_api
from products.signals.backend.facade.billing import (
    TeamSignalsCredits,
    credited_refund_credits_for_org,
    signals_billing_credits_by_team,
    signals_spend_billing_credits_by_team,
    signals_spend_quota_credits_by_team,
)
from products.surveys.backend.models import Survey
from products.surveys.backend.util import (
    SurveyEventProperties,
    get_survey_property_string_expr,
    get_unique_survey_event_uuids_sql_subquery,
)
from products.tasks.backend.facade.billing import (
    ComputeRateCardConfigurationError,
    SandboxComputeUsageByTeam,
    SandboxUsageByTeam,
    get_billable_sandbox_compute_usage_by_team,
    get_task_sandbox_usage_by_team,
)
from products.warehouse_sources.backend.facade.billing import (
    get_free_historical_rows_synced_by_team,
    get_rows_synced_by_team,
)
from products.warehouse_sources.backend.facade.models import DataWarehouseTable, ExternalDataSchema
from products.warehouse_sources.backend.facade.types import ExternalDataSchemaStatus
from products.workflows.backend.facade.contracts import TRANSACTIONAL_EMAIL_ACTION_ID

logger = structlog.get_logger(__name__)
logging.getLogger(__name__).setLevel(logging.INFO)

BILLING_ORGANIZATION_BATCH_SIZE = 1_000

AI_PREPAID_CREDITS_FLAG = "ai-prepaid-credits"
AI_GATEWAY_BILLING_PRODUCTS = ("posthog_ai", "inbox_usage", "replay_vision")
AI_GATEWAY_USAGE_TYPES = ("credit_paid", "overage", "free")


def _ai_gateway_usage_key(product: str, usage_type: str) -> str:
    return f"{product}_{usage_type}_micros_in_period"


# Billing reads these keys by name, so they must match billing's usage keys.
AI_GATEWAY_USAGE_KEYS = tuple(
    _ai_gateway_usage_key(product, usage_type)
    for product in AI_GATEWAY_BILLING_PRODUCTS
    for usage_type in AI_GATEWAY_USAGE_TYPES
)

GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE = 20
GATEWAY_SPONSORED_EVALUATIONS_PER_TRACE = 20
# Gateway generations are emitted after provider completion. The default gateway
# provider timeout bounds how far the caller's spans can precede that event.
GATEWAY_SPONSORSHIP_BACKDATE = timedelta(minutes=5)
GATEWAY_SPONSORSHIP_LOOKAROUND = timedelta(days=1)

# Conversations widget events (fired client-side by posthog-js on pageload).
# Excluded from billable counts because they're generated by PostHog's own
# support widget, not customer instrumentation.
CONVERSATIONS_EVENTS = [
    "$conversations_loaded",
    "$conversations_widget_loaded",
    "$conversations_message_sent",
    "$conversations_user_identified",
    "$conversations_restore_link_requested",
    "$conversations_widget_state_changed",
    "$conversations_back_to_tickets",
]

BILLABLE_EVENT_EXCLUDED_EVENTS = [
    "$feature_flag_called",
    "$experiment_exposure",
    "survey sent",
    "survey shown",
    "survey dismissed",
    "$exception",
    # Emitted server-side on each prompt fetch. Prompt management is free, so the event is an
    # artifact of using the product rather than customer instrumentation.
    LLM_PROMPT_FETCHED_EVENT,
    *CONVERSATIONS_EVENTS,
    # Written by self-driving anomaly scoring, not sent by the customer.
    "$anomaly_score",
    "$anomaly_score_shadow",
    # Written by Replay Vision once per observation, which is already billed in vision credits.
    "$recording_observed",
]


class Period(TypedDict):
    start_inclusive: str
    end_inclusive: str


class TableSizes(TypedDict):
    posthog_event: int
    posthog_sessionrecordingevent: int


CH_BILLING_SETTINGS = {
    "max_execution_time": 5 * 60,  # 5 minutes
}

GATEWAY_SPONSORSHIP_QUERY_SETTINGS = {
    **CH_BILLING_SETTINGS,
    "max_memory_usage": 4 * 1024 * 1024 * 1024,
}

QUERY_RETRIES = 3
QUERY_RETRY_DELAY = 1
QUERY_RETRY_BACKOFF = 2

# `(team_id, count)` rows, the shape `convert_team_usage_rows_to_dict` reads.
TeamUsageRows = list[tuple[int, int]]


@frozen
class ReplayVisionSpendProjection:
    """Each org's Replay vision spend after the report cutoff, on one team so the org report sums to it."""

    scanner_credits: TeamUsageRows
    backfill_credits: TeamUsageRows


# Kafka's default `message.max.bytes` is ~1 MiB. For orgs with several hundred
# teams the per-team breakdown under `teams` makes the report payload exceed
# that limit, and the event is dropped at the broker — silently.
MAX_USAGE_REPORT_PAYLOAD_BYTES = 900_000

USAGE_REPORT_TASK_KWARGS = {
    "queue": CeleryQueue.USAGE_REPORTS.value,
    "ignore_result": True,
    "acks_late": True,
    "reject_on_worker_lost": True,
    "autoretry_for": (Exception,),
    "retry_backoff": 300,  # 5min
    "retry_backoff_max": 1800,  # 30min
    "expires": 14400,  # 4h
}

# The all-org parent can run longer than Redis' default visibility timeout, so
# late acking it can redeliver the same producer while the first copy is alive.
USAGE_REPORT_PARENT_TASK_KWARGS = {
    **USAGE_REPORT_TASK_KWARGS,
    "acks_late": False,
    "reject_on_worker_lost": False,
}

# The parent publishes far faster than the workers consume, so it waits rather than parking the
# whole run in the broker. The workers set the finish time either way.
USAGE_REPORT_QUEUE_MAX_DEPTH = 20_000
USAGE_REPORT_QUEUE_CHECK_INTERVAL = 1_000
USAGE_REPORT_QUEUE_POLL_SECONDS = 5
USAGE_REPORT_QUEUE_MAX_WAIT_SECONDS = 600
# Bounds the whole run, so slow workers can't hold back the billing sends in the same loop.
USAGE_REPORT_QUEUE_MAX_TOTAL_WAIT_SECONDS = 2 * 60 * 60


def _wait_for_usage_reports_queue(max_wait_seconds: float) -> bool:
    """Wait until the usage_reports queue is at or below USAGE_REPORT_QUEUE_MAX_DEPTH.

    Returns False if the depth can't be read or stays above the limit for max_wait_seconds.
    The caller then stops waiting and publishes the rest of the run straight away, as it did
    before pacing.
    """
    deadline = time.monotonic() + max_wait_seconds
    while True:
        try:
            depth = get_celery_broker_client().llen(CeleryQueue.USAGE_REPORTS.value)
        except Exception as err:
            logger.warning("Could not read the usage_reports queue depth, no longer pacing", error=str(err))
            return False

        if depth <= USAGE_REPORT_QUEUE_MAX_DEPTH:
            return True

        if time.monotonic() >= deadline:
            logger.warning(
                "usage_reports queue did not drain in time, no longer pacing",
                depth=depth,
                max_depth=USAGE_REPORT_QUEUE_MAX_DEPTH,
            )
            return False

        time.sleep(USAGE_REPORT_QUEUE_POLL_SECONDS)


# Mutable: `_add_team_report_to_org_reports` accumulates each team's counters into the org's
# `OrgReport` field by field with `setattr`.
@dataclasses.dataclass(frozen=False)
class UsageReportCounters:
    event_count_in_period: int
    enhanced_persons_event_count_in_period: int
    event_count_with_groups_in_period: int
    event_count_from_langfuse_in_period: int
    event_count_from_helicone_in_period: int
    event_count_from_keywords_ai_in_period: int
    event_count_from_traceloop_in_period: int

    # Recordings
    recording_count_in_period: int
    recording_bytes_in_period: int
    zero_duration_recording_count_in_period: int
    mobile_recording_count_in_period: int
    mobile_recording_bytes_in_period: int
    mobile_billable_recording_count_in_period: int

    # Heatmaps
    # Measurement-only counter (like the langfuse/helicone event counts below): heatmaps are not
    # billed today, and there is no billing product mapped to this field, so it stays internal to
    # the "organization usage report" telemetry and never surfaces to customers. It lets us size
    # heatmap interaction volume per team before deciding whether/how to charge for it.
    heatmap_events_count_in_period: int

    # Replay Vision
    replay_vision_credits_used_in_period: int
    replay_vision_observation_count_in_period: int
    replay_vision_scanner_count: int
    replay_vision_scanner_active_count: int
    # Enabled scanners' 30-day credit rate. A snapshot, not usage: billing forecasts Replay Vision spend from it.
    replay_vision_scanner_projected_credits: int
    replay_vision_backfill_committed_credits: int

    # Persons and Groups
    group_types_total: int

    # Dashboards
    dashboard_count: int
    dashboard_template_count: int
    dashboard_shared_count: int
    dashboard_tagged_count: int

    # Feature flags
    ff_count: int
    ff_active_count: int
    decide_requests_count_in_period: int
    local_evaluation_requests_count_in_period: int
    local_evaluation_not_modified_requests_count_in_period: int
    billable_feature_flag_requests_count_in_period: int

    # Queries
    query_app_bytes_read: int
    query_app_rows_read: int
    query_app_duration_ms: int
    query_api_bytes_read: int
    query_api_rows_read: int
    query_api_duration_ms: int

    # API Queries usage
    api_queries_query_count: int
    api_queries_bytes_read: int

    # Event Explorer
    event_explorer_app_bytes_read: int
    event_explorer_app_rows_read: int
    event_explorer_app_duration_ms: int
    event_explorer_api_bytes_read: int
    event_explorer_api_rows_read: int
    event_explorer_api_duration_ms: int

    # Surveys
    survey_count: int
    survey_responses_count_in_period: int

    # Data Warehouse
    rows_synced_in_period: int
    free_historical_rows_synced_in_period: int

    # Data Warehouse metadata
    active_external_data_schemas_in_period: int
    dwh_total_storage_in_s3_in_mib: float
    dwh_tables_storage_in_s3_in_mib: float
    dwh_mat_views_storage_in_s3_in_mib: float

    # Batch Exports metadata
    rows_exported_in_period: int
    active_batch_exports_in_period: int

    # Error Tracking
    issues_created_total: int
    symbol_sets_count: int
    resolved_symbol_sets_count: int
    exceptions_captured_in_period: int
    web_exceptions_captured_in_period: int
    js_lite_exceptions_captured_in_period: int
    node_exceptions_captured_in_period: int
    go_exceptions_captured_in_period: int
    java_exceptions_captured_in_period: int
    ruby_exceptions_captured_in_period: int
    python_exceptions_captured_in_period: int
    android_exceptions_captured_in_period: int
    react_native_exceptions_captured_in_period: int
    ios_exceptions_captured_in_period: int
    flutter_exceptions_captured_in_period: int
    unknown_exceptions_captured_in_period: int

    # AI observability
    ai_event_count_in_period: int
    # The MB is the field to bill, floored per team like logs_mb_in_period. The bytes are report-only.
    ai_overage_bytes_in_period: int
    ai_overage_mb_in_period: int
    ai_ingested_event_count_in_period: int = dataclasses.field(default=0, kw_only=True)
    ai_offline_eval_metric_count_in_period: int = dataclasses.field(default=0, kw_only=True)

    # MCP analytics
    mcp_event_count_in_period: int

    # Business knowledge
    business_knowledge_chunks_in_period: int
    business_knowledge_queries_in_period: int

    # AI Billing Credits (PostHog AI feature usage)
    ai_credits_used_in_period: int
    # The sandbox compute share, already inside ai_credits_used_in_period
    ai_compute_credits_used_in_period: int

    # Signals Billing Credits (flat credits per report whose implementation shipped a PR)
    signals_credits_used_in_period: int
    signals_spend_credits_used_in_period: int

    # PostHog Desktop Billing Credits
    posthog_code_credits_used_in_period: int
    posthog_code_token_credits_used_in_period: int
    sandbox_compute_credits_used_in_period: int
    sandbox_compute_cpu_millicore_seconds_in_period: int
    sandbox_compute_memory_mib_seconds_in_period: int

    # Cloud task sandbox compute, all task origins (raw user-attributed usage from the
    # SandboxSession ledger — unpriced until a billing model is decided; pre-warm time excluded)
    task_sandbox_seconds_in_period: int
    task_sandbox_cpu_core_seconds_in_period: int
    task_sandbox_memory_gib_seconds_in_period: int

    # CDP Delivery
    hog_function_calls_in_period: int
    hog_function_fetch_calls_in_period: int
    cdp_billable_invocations_in_period: int

    # SDK usage
    web_events_count_in_period: int
    web_lite_events_count_in_period: int
    node_events_count_in_period: int
    node_mcp_events_count_in_period: int
    python_mcp_events_count_in_period: int
    rust_mcp_events_count_in_period: int
    go_mcp_events_count_in_period: int
    ruby_mcp_events_count_in_period: int

    # Excluded from web_events_count_in_period, like the other per-SDK MCP counts.
    web_mcp_events_count_in_period: int
    # MCP events by type
    mcp_tool_call_events_count_in_period: int
    mcp_missing_capability_events_count_in_period: int
    mcp_initialize_events_count_in_period: int
    mcp_tools_list_events_count_in_period: int
    mcp_resource_read_events_count_in_period: int
    mcp_resources_list_events_count_in_period: int
    mcp_prompt_get_events_count_in_period: int
    mcp_prompts_list_events_count_in_period: int
    # MCP tool call instrumentation
    mcp_tool_calls_with_intent_count_in_period: int
    mcp_tool_calls_with_session_count_in_period: int
    mcp_identified_tool_calls_count_in_period: int
    mcp_tool_calls_with_conversation_count_in_period: int
    mcp_tool_calls_with_client_count_in_period: int
    mcp_tool_calls_with_parameters_count_in_period: int
    mcp_errored_tool_calls_count_in_period: int
    mcp_distinct_tools_count_in_period: int
    mcp_distinct_servers_count_in_period: int
    mcp_distinct_tool_callers_count_in_period: int
    mcp_distinct_sessions_count_in_period: int

    # SDK usage (continued)
    openclaw_events_count_in_period: int
    opencode_events_count_in_period: int
    posthog_pi_events_count_in_period: int
    posthog_ai_events_count_in_period: int
    posthog_python_ai_events_count_in_period: int
    posthog_dotnet_ai_events_count_in_period: int
    edge_events_count_in_period: int
    convex_events_count_in_period: int
    android_events_count_in_period: int
    kmp_events_count_in_period: int
    flutter_events_count_in_period: int
    ios_events_count_in_period: int
    go_events_count_in_period: int
    java_events_count_in_period: int
    react_native_events_count_in_period: int
    ruby_events_count_in_period: int
    python_events_count_in_period: int
    php_events_count_in_period: int
    laravel_events_count_in_period: int
    dotnet_events_count_in_period: int
    elixir_events_count_in_period: int
    unity_events_count_in_period: int
    godot_events_count_in_period: int
    unreal_events_count_in_period: int
    roblox_events_count_in_period: int
    rust_events_count_in_period: int
    rust_ffi_events_count_in_period: int
    electron_events_count_in_period: int
    active_hog_destinations_in_period: int
    active_hog_transformations_in_period: int

    # Workflow metrics
    workflow_emails_sent_in_period: int
    # Report-only: the part of workflow_emails_sent_in_period sent through the transactional email API.
    workflow_transactional_emails_sent_in_period: int
    workflow_push_sent_in_period: int
    workflow_sms_sent_in_period: int
    workflow_billable_invocations_in_period: int

    # Logs and traces share one billing product, one meter and one free tier, so the billable metric is
    # the combined MB. It is floored once off the summed bytes, so it can come out 1 MB above
    # logs_mb_in_period + apm_tracing_mb_in_period, which each drop their own sub-MB remainder.
    logs_and_traces_mb_in_period: int

    # Logs. The per-signal MB is report-only — it exists so we can see the logs/traces split without
    # billing the two apart.
    logs_bytes_in_period: int
    logs_records_in_period: int
    logs_mb_in_period: int
    # MB ingested under each retention tier. A team that changes retention mid-period splits across
    # tiers. Each tier floors to whole MB independently (bytes // 1_000_000), so the tiers sum to at
    # most logs_mb_in_period. Runs beside logs_retention_mb_days_in_period until billing leaves fixed tiers.
    logs_retention_14d_mb_in_period: int
    logs_retention_30d_mb_in_period: int
    logs_retention_90d_mb_in_period: int
    # Byte-days of retention floored to whole MB-days (retention_byte_days // 1_000_000): ingested bytes
    # weighted by the days of storage that start in the period, so it scales to any retention day count.
    # Zero for teams on the default retention; they are covered by logs_mb_in_period alone. Report-only.
    logs_retention_mb_days_in_period: int
    # Per-SDK split of logs_records_in_period, which on its own has no SDK dimension. Keyed off the
    # telemetry.sdk.name resource attribute each SDK sets on every record. See SDK_TELEMETRY_NAMES.
    web_logs_records_in_period: int
    ios_logs_records_in_period: int
    react_native_logs_records_in_period: int
    android_logs_records_in_period: int
    flutter_logs_records_in_period: int
    ruby_logs_records_in_period: int
    # Distinct log patterns, a measure of how varied a team's logs are. Report-only: it tells real
    # usage apart from a test ping and does not feed any billed field.
    logs_distinct_patterns_in_period: int

    # Distributed Tracing (APM). apm_tracing_mb_in_period is report-only, like logs_mb_in_period.
    apm_tracing_bytes_in_period: int
    apm_tracing_spans_in_period: int
    apm_tracing_mb_in_period: int

    # Metrics (OTel). Report-only while the product is in alpha — makes per-team ingestion
    # visible fleet-wide, the same signal logs_records_in_period provides for logs.
    metrics_records_in_period: int
    metrics_mb_in_period: int


# Instance metadata to be included in overall report
@dataclasses.dataclass
class InstanceMetadata:
    deployment_infrastructure: str
    realm: str
    period: Period
    site_url: str
    product: str
    helm: Optional[dict]
    clickhouse_version: Optional[str]
    users_who_logged_in: Optional[list[dict[str, Union[str, int]]]]
    users_who_logged_in_count: Optional[int]
    users_who_signed_up: Optional[list[dict[str, Union[str, int]]]]
    users_who_signed_up_count: Optional[int]
    table_sizes: Optional[TableSizes]
    plugins_installed: Optional[dict]
    plugins_enabled: Optional[dict]
    instance_tag: str


@dataclasses.dataclass(frozen=False)
class OrgReport(UsageReportCounters):
    date: str
    organization_id: str
    organization_name: str
    organization_created_at: str
    organization_user_count: int
    team_count: int
    teams: dict[str, UsageReportCounters]
    usage_sources: dict[str, UsageCounterMode] | None = dataclasses.field(default=None, kw_only=True)
    counter_comparisons: dict[str, UsageCounterComparison] | None = dataclasses.field(default=None, kw_only=True)
    # The AI gateway's usage for the day in integer micro-dollars, from `add_ai_gateway_usage`.
    # A None key stays out of the report.
    posthog_ai_credit_paid_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    posthog_ai_overage_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    posthog_ai_free_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    inbox_usage_credit_paid_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    inbox_usage_overage_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    inbox_usage_free_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    replay_vision_credit_paid_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    replay_vision_overage_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)
    replay_vision_free_micros_in_period: int | None = dataclasses.field(default=None, kw_only=True)


@dataclasses.dataclass
class FullUsageReport(OrgReport, InstanceMetadata):
    pass


def fetch_table_size(table_name: str) -> int:
    return fetch_sql("SELECT pg_total_relation_size(%s) as size", (table_name,))[0].size


def fetch_sql(sql_: str, params: tuple[Any, ...]) -> list[Any]:
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL(sql_), params)
        return namedtuplefetchall(cursor)


def get_product_name(realm: str, has_license: bool) -> str:
    if realm == "cloud":
        return "cloud"
    elif realm in {"hosted", "hosted-clickhouse"}:
        return "scale" if has_license else "open source"
    else:
        return "unknown"


def get_instance_metadata(period: DayRange) -> InstanceMetadata:
    has_license = False

    if settings.EE_AVAILABLE:
        license = get_cached_instance_license()
        has_license = license is not None

    realm = get_instance_realm()
    metadata = InstanceMetadata(
        deployment_infrastructure=os.getenv("DEPLOYMENT", "unknown"),
        realm=realm,
        period={
            "start_inclusive": period.start.isoformat(),
            "end_inclusive": period.end.isoformat(),
        },
        site_url=settings.SITE_URL,
        product=get_product_name(realm, has_license),
        # Non-cloud vars
        helm=None,
        clickhouse_version=None,
        users_who_logged_in=None,
        users_who_logged_in_count=None,
        users_who_signed_up=None,
        users_who_signed_up_count=None,
        table_sizes=None,
        plugins_installed=None,
        plugins_enabled=None,
        instance_tag=INSTANCE_TAG,
    )

    if realm != "cloud":
        metadata.helm = get_helm_info_env()
        metadata.clickhouse_version = str(version_requirement.get_clickhouse_version())

        metadata.users_who_logged_in = [
            (
                {"id": user.id, "distinct_id": user.distinct_id}
                if user.anonymize_data
                else {
                    "id": user.id,
                    "distinct_id": user.distinct_id,
                    "first_name": user.first_name,
                    "email": user.email,
                }
            )
            for user in User.objects.filter(is_active=True, last_login__gte=period.start, last_login__lte=period.end)
        ]
        metadata.users_who_logged_in_count = len(metadata.users_who_logged_in)

        metadata.users_who_signed_up = [
            (
                {"id": user.id, "distinct_id": user.distinct_id}
                if user.anonymize_data
                else {
                    "id": user.id,
                    "distinct_id": user.distinct_id,
                    "first_name": user.first_name,
                    "email": user.email,
                }
            )
            for user in User.objects.filter(
                is_active=True,
                date_joined__gte=period.start,
                date_joined__lte=period.end,
            )
        ]
        metadata.users_who_signed_up_count = len(metadata.users_who_signed_up)

        metadata.table_sizes = {
            "posthog_event": fetch_table_size("posthog_event"),
            "posthog_sessionrecordingevent": fetch_table_size("posthog_sessionrecordingevent"),
        }

        plugin_configs = PluginConfig.objects.select_related("plugin").all()

        metadata.plugins_installed = dict(Counter(plugin_config.plugin.name for plugin_config in plugin_configs))
        metadata.plugins_enabled = dict(
            Counter(plugin_config.plugin.name for plugin_config in plugin_configs if plugin_config.enabled)
        )

    return metadata


def get_org_user_count(organization_id: str) -> int:
    return OrganizationMembership.objects.filter(organization_id=organization_id).count()


@cached(cache={})
def get_ph_client(*args: Any, **kwargs: Any) -> PostHogClient:
    return PostHogClient("sTMFPsFhdP1Ssg", *args, **kwargs)


@shared_task(**USAGE_REPORT_TASK_KWARGS, max_retries=3, rate_limit="5/s")
@skip_team_scope_audit
def send_report_to_billing_service(org_id: str, report: dict[str, Any]) -> None:
    if not settings.EE_AVAILABLE:
        return

    from ee.billing.billing_manager import BillingManager, build_billing_token
    from ee.billing.billing_types import BillingStatus
    from ee.settings import BILLING_SERVICE_URL

    try:
        license = get_cached_instance_license()
        if not license or not license.is_v2_license:
            return

        organization = Organization.objects.get(id=org_id)
        if not organization:
            return

        token = build_billing_token(license, organization)
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = requests.post(f"{BILLING_SERVICE_URL}/api/usage", json=report, headers=headers, timeout=30)
        if response.status_code != 200:
            raise Exception(
                f"Failed to send usage report to billing service code:{response.status_code} response:{response.text}"
            )

        response_data: BillingStatus = response.json()
        BillingManager(license).update_org_details(organization, response_data)

    except Exception as err:
        logger.exception(
            f"[Send Usage Report To Billing] Usage Report failed sending to Billing for organization: {org_id}: {err}"
        )
        capture_exception(err)
        capture_event(
            pha_client=get_ph_client(
                sync_mode=True, max_retries=SYNC_SEND_MAX_RETRIES, timeout=SYNC_SEND_TIMEOUT_SECONDS
            ),
            name=f"organization usage report to billing service failure",
            organization_id=org_id,
            properties={"err": str(err)},
        )
        raise


def _execute_split_query(
    begin: datetime,
    end: datetime,
    query_template: str,
    params: dict,
    num_splits: int = 2,
    combine_results_func: Optional[Callable[[list], Any]] = None,
) -> Any:
    """
    Helper function to execute a query split into multiple parts to reduce load.
    Splits the time period into num_splits parts and runs separate queries, then combines the results.

    Args:
        begin: Start of the time period
        end: End of the time period
        query_template: SQL query template with %(begin)s and %(end)s placeholders
        params: Additional parameters for the query
        num_splits: Number of time splits to make (default: 2)
        combine_results_func: Optional function to combine results from multiple queries
                             If None, uses the default team_id count combiner

    Returns:
        Combined query results
    """
    # Calculate the time interval for each split
    time_delta = (end - begin) / num_splits

    all_results = []

    # Execute query for each time split
    for i in range(num_splits):
        split_begin = begin + (time_delta * i)
        split_end = begin + (time_delta * (i + 1))

        # For the last split, use the exact end time to avoid rounding issues
        if i == num_splits - 1:
            split_end = end

        # Create a copy of params and update with the split time range
        split_params = params.copy()
        split_params["begin"] = split_begin
        split_params["end"] = split_end

        # Execute the query for this time split
        split_result = sync_execute(
            query_template,
            split_params,
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

        all_results.append(split_result)

    # If no custom combine function is provided, use the default team_id count combiner
    if combine_results_func is None:
        return _combine_team_count_results(all_results)
    else:
        return combine_results_func(all_results)


def _execute_calendar_aligned_split_query(
    begin: datetime,
    end: datetime,
    query_template: str,
    params: dict,
    num_splits: int,
    combine_results_func: Optional[Callable[[list], Any]] = None,
) -> Any:
    """Like `_execute_split_query`, but every split boundary lands on midnight.

    A dedup key containing `toDate(timestamp)` only sums correctly across splits when no split
    cuts a day in half: a duplicate row pair straddling the boundary lands one row in each split
    and so is deduped by neither. `combine_results_func` mirrors `_execute_split_query`'s — leave
    it unset for flat `(team_id, count)` rows, pass one when grouping by a second dimension.
    """
    total_days = (end.date() - begin.date()).days
    split_boundaries = {begin, end}

    for split_index in range(1, num_splits):
        day_offset = (total_days * split_index + num_splits - 1) // num_splits
        split_boundary = begin.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day_offset)
        if begin < split_boundary < end:
            split_boundaries.add(split_boundary)

    ordered_boundaries = sorted(split_boundaries)
    all_results = []
    for split_begin, split_end in zip(ordered_boundaries, ordered_boundaries[1:]):
        split_params = params | {"begin": split_begin, "end": split_end}
        all_results.append(
            sync_execute(
                query_template,
                split_params,
                workload=Workload.OFFLINE,
                settings=CH_BILLING_SETTINGS,
                ch_user=ClickHouseUser.BILLING,
            )
        )

    if combine_results_func is None:
        return _combine_team_count_results(all_results)
    return combine_results_func(all_results)


def _combine_team_count_results(results_list: list) -> list[tuple[int, int]]:
    """
    Default function to combine results from multiple queries that return (team_id, count) tuples.

    Args:
        results_list: List of query results, each containing (team_id, count) tuples

    Returns:
        Combined list of (team_id, count) tuples
    """
    team_counts: dict[int, int] = {}

    # Combine all results
    for results in results_list:
        for team_id, count in results:
            if team_id in team_counts:
                team_counts[team_id] += count
            else:
                team_counts[team_id] = count

    # Convert back to the expected format
    return list(team_counts.items())


def _flatten_split_query_results(results_list: list[list[Any]]) -> list[Any]:
    return [row for rows in results_list for row in rows]


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_billable_event_count_in_period(
    begin: datetime, end: datetime, count_distinct: bool = False
) -> list[tuple[int, int]]:
    # count only unique events
    # Duplicate events will be eventually removed by ClickHouse and likely came from our library or pipeline.
    # We shouldn't bill for these. However counting unique events is more expensive, and likely to fail on longer time ranges.
    # So, we count uniques in small time periods only, controlled by the count_distinct parameter.
    if count_distinct:
        # Uses the same expression as the one used to de-duplicate events on the merge tree:
        # https://github.com/PostHog/posthog/blob/master/posthog/models/event/sql.py#L92
        distinct_expression = "distinct toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid)"
    else:
        distinct_expression = "1"

    # nosemgrep: clickhouse-fstring-param-audit - events table/count expression are internal fragments
    query_template = f"""
        SELECT team_id, count({distinct_expression}) as count
        FROM {events_read_table(use_new_events_schema(None))}
        WHERE timestamp >= %(begin)s AND timestamp < %(end)s
            AND event NOT IN %(excluded_events)s
            AND NOT startsWith(event, %(ai_event_prefix)s)
        GROUP BY team_id
    """

    with tags_context(product=Product.PRODUCT_ANALYTICS, feature=Feature.USAGE_REPORT):
        return _execute_split_query(
            begin,
            end,
            query_template,
            {"excluded_events": BILLABLE_EVENT_EXCLUDED_EVENTS, "ai_event_prefix": AI_EVENT_NAME_PREFIX},
            num_splits=12,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_billable_enhanced_persons_event_count_in_period(
    begin: datetime, end: datetime, count_distinct: bool = False
) -> list[tuple[int, int]]:
    # count only unique events
    # Duplicate events will be eventually removed by ClickHouse and likely came from our library or pipeline.
    # We shouldn't bill for these. However counting unique events is more expensive, and likely to fail on longer time ranges.
    # So, we count uniques in small time periods only, controlled by the count_distinct parameter.
    if count_distinct:
        # Uses the same expression as the one used to de-duplicate events on the merge tree:
        # https://github.com/PostHog/posthog/blob/master/posthog/models/event/sql.py#L92
        distinct_expression = "distinct toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid)"
    else:
        distinct_expression = "1"

    # nosemgrep: clickhouse-fstring-param-audit - events table/count expression are internal fragments
    query_template = f"""
        SELECT team_id, count({distinct_expression}) as count
        FROM {events_read_table(use_new_events_schema(None))}
        WHERE timestamp >= %(begin)s AND timestamp < %(end)s
            AND event NOT IN %(excluded_events)s
            AND NOT startsWith(event, %(ai_event_prefix)s)
            AND person_mode IN ('full', 'force_upgrade')
        GROUP BY team_id
    """

    with tags_context(product=Product.PRODUCT_ANALYTICS, feature=Feature.USAGE_REPORT):
        return _execute_split_query(
            begin,
            end,
            query_template,
            {"excluded_events": BILLABLE_EVENT_EXCLUDED_EVENTS, "ai_event_prefix": AI_EVENT_NAME_PREFIX},
            num_splits=12,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_event_count_with_groups_in_period(
    begin: datetime, end: datetime, count_distinct: bool = False
) -> TeamUsageRows:
    # Uses the same exclusions and de-duplication as the billable enhanced persons count,
    # so that a group event count is never larger than the identified event count it is a subset of.
    if count_distinct:
        distinct_expression = "distinct toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid)"
    else:
        distinct_expression = "1"

    use_new = use_new_events_schema(None)
    group_columns = [f"properties.`$group_{i}`" if use_new else f"$group_{i}" for i in range(5)]
    # nosemgrep: clickhouse-fstring-param-audit - events table/count expression/group columns are internal fragments
    query_template = f"""
        SELECT team_id, count({distinct_expression}) as count
        FROM {events_read_table(use_new)}
        WHERE timestamp >= %(begin)s AND timestamp < %(end)s
            AND event NOT IN %(excluded_events)s
            AND NOT startsWith(event, %(ai_event_prefix)s)
            AND ({" OR ".join(f"{column} != ''" for column in group_columns)})
        GROUP BY team_id
    """

    with tags_context(product=Product.GROUP_ANALYTICS, feature=Feature.USAGE_REPORT):
        return _execute_split_query(
            begin,
            end,
            query_template,
            {"excluded_events": BILLABLE_EVENT_EXCLUDED_EVENTS, "ai_event_prefix": AI_EVENT_NAME_PREFIX},
            num_splits=12,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_mcp_event_count_in_period(begin: datetime, end: datetime) -> TeamUsageRows:
    # Same table and dedup key as `get_teams_with_billable_event_count_in_period`, but split at midnight,
    # so two copies of one event a few hours apart still count once.
    # nosemgrep: clickhouse-fstring-param-audit - the events table is an internal fragment
    query_template = f"""
        SELECT team_id, count(distinct toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid)) as count
        FROM {events_read_table(use_new_events_schema(None))}
        WHERE timestamp >= %(begin)s AND timestamp < %(end)s
            AND startsWith(event, %(mcp_event_prefix)s)
        GROUP BY team_id
    """

    with tags_context(product=Product.MCP_ANALYTICS, feature=Feature.USAGE_REPORT):
        return _execute_calendar_aligned_split_query(
            begin,
            end,
            query_template,
            {"mcp_event_prefix": MCP_EVENT_NAME_PREFIX},
            num_splits=12,
        )


@frozen
class _AISubSDKEventMetricCounts:
    counts_by_metric: dict[str, list[tuple[int, int]]]
    parent_subtractions: dict[str, dict[int, int]]


def _get_ai_sub_sdk_event_metric_counts(
    begin: datetime,
    end: datetime,
    sdk_metrics: Sequence[tuple[str, str | None, str]],
    lib_expression: str,
    ai_lib_expression: str,
    use_new_events_schema: bool,
) -> _AISubSDKEventMetricCounts:
    ai_sdk_to_metric: dict[tuple[str, str], str] = {}
    parent_metric_by_lib = {lib: sdk_metric for lib, ai_lib, sdk_metric in sdk_metrics if ai_lib is None}
    ai_parent_libs: list[str] = []
    ai_libs: list[str] = []
    for lib, ai_lib, sdk_metric in sdk_metrics:
        if ai_lib is None:
            continue
        ai_sdk_to_metric[(lib, ai_lib)] = sdk_metric
        if lib not in ai_parent_libs:
            ai_parent_libs.append(lib)
        if ai_lib not in ai_libs:
            ai_libs.append(ai_lib)

    if not ai_sdk_to_metric:
        return _AISubSDKEventMetricCounts(counts_by_metric={}, parent_subtractions={})

    quoted_ai_parent_libs = ", ".join(f"'{lib}'" for lib in ai_parent_libs)
    quoted_ai_libs = ", ".join(f"'{ai_lib}'" for ai_lib in ai_libs)
    # nosemgrep: clickhouse-fstring-param-audit - SDK property expressions come from internal helpers
    query_template = f"""
        SELECT
            team_id,
            {lib_expression} AS sdk_lib,
            {ai_lib_expression} AS ai_lib,
            count(1) as count
        FROM {events_read_table(use_new_events_schema)}
        PREWHERE timestamp >= %(begin)s AND timestamp < %(end)s
            AND startsWith(event, '$ai_')
        -- Property expressions stay out of PREWHERE: the native-JSON reader calls an executable UDF,
        -- which ClickHouse cannot resolve inside PREWHERE (it fails with "Unknown function").
        WHERE {lib_expression} IN ({quoted_ai_parent_libs})
            AND {ai_lib_expression} IN ({quoted_ai_libs})
        GROUP BY team_id, sdk_lib, ai_lib
    """

    ai_rows = _execute_split_query(
        begin=begin,
        end=end,
        query_template=query_template,
        params={},
        num_splits=12,
        combine_results_func=_flatten_split_query_results,
    )

    ai_counts_by_metric: dict[str, dict[int, int]] = {metric_name: {} for metric_name in ai_sdk_to_metric.values()}
    parent_subtractions: dict[str, dict[int, int]] = {}
    for team_id, sdk_lib, ai_lib, count in ai_rows:
        metric_name = ai_sdk_to_metric.get((sdk_lib, ai_lib))
        parent_metric_name = parent_metric_by_lib.get(sdk_lib)
        if metric_name is None or parent_metric_name is None:
            continue
        team_counts = ai_counts_by_metric[metric_name]
        team_counts[team_id] = team_counts.get(team_id, 0) + count
        parent_team_counts = parent_subtractions.setdefault(parent_metric_name, {})
        parent_team_counts[team_id] = parent_team_counts.get(team_id, 0) + count

    return _AISubSDKEventMetricCounts(
        counts_by_metric={
            metric_name: list(team_counts.items()) for metric_name, team_counts in ai_counts_by_metric.items()
        },
        parent_subtractions=parent_subtractions,
    )


MCP_ANALYTICS_EVENT_METRICS: dict[str, str] = {
    "$mcp_tool_call": "mcp_tool_call_events",
    "$mcp_missing_capability": "mcp_missing_capability_events",
    "$mcp_initialize": "mcp_initialize_events",
    "$mcp_tools_list": "mcp_tools_list_events",
    "$mcp_resource_read": "mcp_resource_read_events",
    "$mcp_resources_list": "mcp_resources_list_events",
    "$mcp_prompt_get": "mcp_prompt_get_events",
    "$mcp_prompts_list": "mcp_prompts_list_events",
}


WEB_MCP_RAW_EVENT_ROWS = "web_mcp_raw_event_rows"


def _mcp_tool_call_quality_expressions(prop: Callable[[str], str]) -> dict[str, str]:
    is_tool_call = "event = '$mcp_tool_call'"
    is_error = f"{prop('$mcp_is_error')} = 'true'"
    session = prop("$session_id")
    server = prop("$mcp_server_name")
    # Raw-SQL copy of EFFECTIVE_TOOL_SQL in products/mcp_analytics/backend/hogql_queries/base.py, so an exec call
    # counts its inner tool.
    tool = f"""coalesce(
        nullIf({prop("$mcp_exec_tool_call_name")}, ''),
        if({prop("$mcp_tool_name")} = 'exec' AND {prop("$mcp_exec_verb")} = 'call',
           nullIf(nullIf({prop("$mcp_exec_target_tool")}, ''), 'unrecognized'), NULL),
        {prop("$mcp_tool_name")}
    )"""
    # Raw rows, unlike the deduplicated event counts: duplicates are rare, and a uniqExact set per metric
    # would multiply the query's memory.
    return {
        "mcp_tool_calls_with_intent": f"countIf({is_tool_call} AND {prop('$mcp_intent')} != '')",
        "mcp_tool_calls_with_session": f"countIf({is_tool_call} AND {session} != '')",
        # The MCP SDKs set distinct_id to the identified user, else a session ID, else 'anonymous'.
        "mcp_identified_tool_calls": f"countIf({is_tool_call} AND distinct_id != 'anonymous' AND distinct_id != {session} AND distinct_id != {prop('$mcp_session_id')})",
        "mcp_tool_calls_with_conversation": f"countIf({is_tool_call} AND {prop('$mcp_conversation_id')} != '')",
        "mcp_tool_calls_with_client": f"countIf({is_tool_call} AND {prop('$mcp_client_name')} != '')",
        "mcp_tool_calls_with_parameters": f"countIf({is_tool_call} AND {prop('$mcp_parameters')} != '')",
        "mcp_errored_tool_calls": f"countIf({is_tool_call} AND {is_error})",
        # Distinct counts are per team and split, and the report sums them, so a value seen in two teams counts twice.
        "mcp_distinct_tools": f"uniqIf({tool}, {is_tool_call} AND {tool} != '')",
        "mcp_distinct_servers": f"uniqIf({server}, {is_tool_call} AND {server} != '')",
        "mcp_distinct_tool_callers": f"uniqIf(distinct_id, {is_tool_call})",
        "mcp_distinct_sessions": f"uniqIf({session}, {is_tool_call} AND {session} != '')",
    }


MCP_TOOL_CALL_QUALITY_METRICS = tuple(_mcp_tool_call_quality_expressions(lambda name: ""))


def _get_mcp_analytics_event_metric_counts(begin: datetime, end: datetime) -> dict[str, list[tuple[int, int]]]:
    """Keep MCP metrics on `events`, whose ORDER BY key matches their dedup expression.

    The native-JSON table sorts by full-precision timestamp and raw distinct_id/uuid instead.
    Moving these metrics onto that table requires changing their deduplication together.
    """
    interface_expression, _ = get_property_string_expr(
        "events", "$mcp_interface", "'$mcp_interface'", "properties", use_new_events_schema=False
    )
    library_expression, _ = get_property_string_expr(
        "events", "$lib", "'$lib'", "properties", use_new_events_schema=False
    )
    quality_expressions = _mcp_tool_call_quality_expressions(
        lambda name: get_property_string_expr("events", name, f"'{name}'", "properties", use_new_events_schema=False)[0]
    )
    metric_names = (
        *MCP_ANALYTICS_EVENT_METRICS.values(),
        "web_mcp_events",
        WEB_MCP_RAW_EVENT_ROWS,
        *quality_expressions,
    )
    metric_expressions = ",\n            ".join(
        f"uniqExactIf(event_key, event = %({metric_name})s) AS {metric_name}"
        for metric_name in MCP_ANALYTICS_EVENT_METRICS.values()
    )
    quality_metric_expressions = ",\n            ".join(
        f"{expression} AS {metric_name}" for metric_name, expression in quality_expressions.items()
    )
    # nosemgrep: clickhouse-fstring-param-audit - metric names and property expressions come from internal definitions
    query_template = f"""
        WITH
            tuple(toDate(timestamp), event, cityHash64(distinct_id), cityHash64(uuid)) AS event_key,
            if(
                {library_expression} = %(web_mcp_lib)s,
                {interface_expression} = %(web_mcp_interface)s,
                0
            ) AS is_web_mcp
        SELECT
            team_id,
            {metric_expressions},
            uniqExactIf(event_key, is_web_mcp) AS web_mcp_events,
            countIf(is_web_mcp) AS {WEB_MCP_RAW_EVENT_ROWS},
            {quality_metric_expressions}
        FROM events
        PREWHERE timestamp >= %(begin)s AND timestamp < %(end)s
            AND startsWith(event, %(mcp_event_prefix)s)
        GROUP BY team_id
    """

    def combine_mcp_analytics_results(results_list: list) -> dict[str, list[tuple[int, int]]]:
        counts_by_metric: dict[str, dict[int, int]] = {metric_name: {} for metric_name in metric_names}
        for results in results_list:
            for team_id, *counts in results:
                for metric_name, count in zip(metric_names, counts, strict=True):
                    if count:
                        team_counts = counts_by_metric[metric_name]
                        team_counts[team_id] = team_counts.get(team_id, 0) + count
        return {metric_name: list(team_counts.items()) for metric_name, team_counts in counts_by_metric.items()}

    return _execute_calendar_aligned_split_query(
        begin=begin,
        end=end,
        query_template=query_template,
        params={
            "mcp_event_prefix": MCP_EVENT_NAME_PREFIX,
            "web_mcp_interface": "webmcp",
            "web_mcp_lib": "web",
            **{metric_name: event for event, metric_name in MCP_ANALYTICS_EVENT_METRICS.items()},
        },
        num_splits=12,
        combine_results_func=combine_mcp_analytics_results,
    )


# MCP usage is an SDK's `$mcp_*` events under its base `$lib` or `-mcp` label. A `-mcp` label can also
# cover app events (@posthog/mcp labels its whole client), so `sdk_metrics` counts those as the plain SDK.
MCP_SDK_EVENT_METRICS: dict[str, tuple[str, ...]] = {
    "node_mcp_events": ("posthog-node", "posthog-node-mcp"),
    "python_mcp_events": ("posthog-python", "posthog-python-mcp"),
    "rust_mcp_events": ("posthog-rs", "posthog-rs-mcp"),
    "go_mcp_events": ("posthog-go", "posthog-go-mcp"),
    "ruby_mcp_events": ("posthog-ruby", "posthog-rails", "posthog-ruby-mcp"),
}


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_all_event_metrics_in_period(begin: datetime, end: datetime) -> dict[str, list[tuple[int, int]]]:
    use_new = use_new_events_schema(None)
    # Check if $lib and $ai_lib are materialized
    lib_expression, _ = get_property_string_expr(
        "events", "$lib", "'$lib'", "properties", use_new_events_schema=use_new
    )
    ai_lib_expression, _ = get_property_string_expr(
        "events", "$ai_lib", "'$ai_lib'", "properties", use_new_events_schema=use_new
    )
    event_prefix_metrics = (
        ("helicone%%", "helicone_events"),
        ("langfuse%%", "langfuse_events"),
        ("keywords_ai%%", "keywords_ai_events"),
        ("traceloop%%", "traceloop_events"),
    )
    sdk_metrics = (
        ("web", None, "web_events"),
        ("js", None, "web_lite_events"),
        ("posthog-node", "posthog-openclaw", "openclaw_events"),
        ("posthog-node", "posthog-opencode", "opencode_events"),
        ("posthog-node", "@posthog/pi", "posthog_pi_events"),
        ("posthog-node", "posthog-ai", "posthog_ai_events"),
        ("posthog-node-mcp", "posthog-ai", "posthog_ai_events"),
        ("posthog-node", None, "node_events"),
        ("posthog-node-mcp", None, "node_events"),
        ("posthog-python-mcp", "posthog-ai", "posthog_python_ai_events"),
        ("posthog-python-mcp", None, "python_events"),
        ("posthog-rs-mcp", None, "rust_events"),
        ("posthog-go-mcp", None, "go_events"),
        ("posthog-ruby-mcp", None, "ruby_events"),
        ("posthog-edge", None, "edge_events"),
        ("posthog-convex", None, "convex_events"),
        ("posthog-android", None, "android_events"),
        ("posthog-kmp", None, "kmp_events"),
        ("posthog-flutter", None, "flutter_events"),
        ("posthog-ios", None, "ios_events"),
        ("posthog-go", None, "go_events"),
        ("posthog-java", None, "java_events"),
        ("posthog-server", None, "java_events"),
        ("posthog-react-native", None, "react_native_events"),
        ("posthog-ruby", None, "ruby_events"),
        ("posthog-rails", None, "ruby_events"),
        ("posthog-python", "posthog-ai", "posthog_python_ai_events"),
        ("posthog-python", None, "python_events"),
        ("posthog-php", None, "php_events"),
        ("posthog-laravel", None, "laravel_events"),
        ("posthog-dotnet", "posthog-ai", "posthog_dotnet_ai_events"),
        ("posthog-aspnetcore", "posthog-ai", "posthog_dotnet_ai_events"),
        ("posthog-dotnet", None, "dotnet_events"),
        ("posthog-aspnetcore", None, "dotnet_events"),
        ("posthog-elixir", None, "elixir_events"),
        ("posthog-unity", None, "unity_events"),
        ("posthog-godot", None, "godot_events"),
        ("posthog-unreal", None, "unreal_events"),
        ("posthog-roblox", None, "roblox_events"),
        ("posthog-rs", None, "rust_events"),
        ("posthog-rs-ffi", None, "rust_ffi_events"),
        ("posthog-electron", None, "electron_events"),
    )
    tracked_libs = tuple(
        dict.fromkeys(
            [
                *(lib for lib, _ai_lib, _metric in sdk_metrics),
                *(lib for libs in MCP_SDK_EVENT_METRICS.values() for lib in libs),
            ]
        )
    )
    quoted_tracked_libs = ", ".join(f"'{lib}'" for lib in tracked_libs)
    metric_filter_conditions = [f"event LIKE '{event_prefix}'" for event_prefix, _metric in event_prefix_metrics]
    metric_filter_conditions.append(f"{lib_expression} IN ({quoted_tracked_libs})")
    metric_filter = "\n            OR ".join(metric_filter_conditions)
    # The main scan classifies SDKs by $lib only, so it never reads the `properties` blob. The AI
    # sub-SDK split (openclaw / posthog_pi / posthog_ai, keyed by $ai_lib) is computed separately
    # below over only the $ai_* events, where $ai_lib actually lives, and folded back in instead
    # of reading `properties` for every posthog-node event just to check $ai_lib.
    metric_conditions = [f"event LIKE '{event_prefix}', '{metric}'" for event_prefix, metric in event_prefix_metrics]
    # MCP branches come before the `$lib` branches, so an `$mcp_*` event counts as MCP usage only.
    for metric, libs in MCP_SDK_EVENT_METRICS.items():
        quoted_libs = ", ".join(f"'{lib}'" for lib in libs)
        metric_conditions.append(
            f"startsWith(event, '{MCP_EVENT_NAME_PREFIX}') AND {lib_expression} IN ({quoted_libs}), '{metric}'"
        )
    for lib, ai_lib, metric in sdk_metrics:
        if ai_lib is None:
            metric_conditions.append(f"{lib_expression} = '{lib}', '{metric}'")
    metric_conditions.append("'other'")
    metric_expression = ",\n                ".join(metric_conditions)

    # nosemgrep: clickhouse-fstring-param-audit - SDK property expressions come from internal helpers
    query_template = f"""
        SELECT
            team_id,
            multiIf(
                {metric_expression}
            ) AS metric,
            count(1) as count
        FROM {events_read_table(use_new)}
        PREWHERE timestamp >= %(begin)s AND timestamp < %(end)s
        WHERE (
            {metric_filter}
        )
        GROUP BY team_id, metric
    """

    # Define a custom function to combine results from multiple queries
    def combine_event_metrics_results(
        results_list: list,
    ) -> dict[str, list[tuple[int, int]]]:
        metrics: dict[str, dict[int, int]] = {
            "helicone_events": {},
            "langfuse_events": {},
            "keywords_ai_events": {},
            "traceloop_events": {},
            "web_events": {},
            "web_lite_events": {},
            "node_events": {},
            "node_mcp_events": {},
            "python_mcp_events": {},
            "rust_mcp_events": {},
            "go_mcp_events": {},
            "ruby_mcp_events": {},
            "openclaw_events": {},
            "opencode_events": {},
            "posthog_pi_events": {},
            "posthog_ai_events": {},
            "posthog_python_ai_events": {},
            "posthog_dotnet_ai_events": {},
            "edge_events": {},
            "convex_events": {},
            "android_events": {},
            "kmp_events": {},
            "flutter_events": {},
            "ios_events": {},
            "go_events": {},
            "java_events": {},
            "react_native_events": {},
            "ruby_events": {},
            "python_events": {},
            "php_events": {},
            "laravel_events": {},
            "dotnet_events": {},
            "elixir_events": {},
            "unity_events": {},
            "godot_events": {},
            "unreal_events": {},
            "roblox_events": {},
            "rust_events": {},
            "rust_ffi_events": {},
            "electron_events": {},
        }

        # Process each result set
        for results in results_list:
            for team_id, metric, count in results:
                if metric in metrics:  # Make sure the metric exists in our dictionary
                    if team_id in metrics[metric]:
                        metrics[metric][team_id] += count
                    else:
                        metrics[metric][team_id] = count

        # Convert to the expected format
        result = {}
        for metric, team_counts in metrics.items():
            result[metric] = list(team_counts.items())

        return result

    with tags_context(product=Product.PRODUCT_ANALYTICS, feature=Feature.USAGE_REPORT):
        metrics = _execute_split_query(
            begin=begin,
            end=end,
            query_template=query_template,
            params={},
            num_splits=12,
            combine_results_func=combine_event_metrics_results,
        )
        ai_sub_sdk_metric_counts = _get_ai_sub_sdk_event_metric_counts(
            begin=begin,
            end=end,
            sdk_metrics=sdk_metrics,
            lib_expression=lib_expression,
            ai_lib_expression=ai_lib_expression,
            use_new_events_schema=use_new,
        )
        mcp_analytics_counts_by_metric = _get_mcp_analytics_event_metric_counts(begin=begin, end=end)

    # The base scan can't split out WebMCP events because that needs `$mcp_interface` from `properties`.
    parent_subtractions = dict(ai_sub_sdk_metric_counts.parent_subtractions)
    # web_events counts duplicate rows, so subtract raw WebMCP rows rather than the deduplicated metric.
    # The raw rows always come from `events`. When the base scan reads `events_json`, the two tables can
    # collapse duplicates differently, so this subtraction is approximate. Keep both scans on one table if
    # the MCP query moves.
    if web_mcp_rows := dict(mcp_analytics_counts_by_metric.pop(WEB_MCP_RAW_EVENT_ROWS)):
        parent_subtractions["web_events"] = web_mcp_rows
    # Remove sub-SDK events from each parent metric. max(0, count) guards against cross-query ingestion jitter.
    for parent_metric, team_subtractions in parent_subtractions.items():
        metrics[parent_metric] = [
            (team_id, max(0, count - team_subtractions.get(team_id, 0))) for team_id, count in metrics[parent_metric]
        ]
    metrics.update(ai_sub_sdk_metric_counts.counts_by_metric)
    metrics.update(mcp_analytics_counts_by_metric)

    return metrics


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_recording_count_in_period(
    begin: datetime, end: datetime, snapshot_source: Literal["mobile", "web"] = "web"
) -> list[tuple[int, int]]:
    previous_begin = begin - (end - begin)

    with tags_context(
        product=Product.MOBILE_REPLAY if snapshot_source == "mobile" else Product.REPLAY,
        feature=Feature.USAGE_REPORT,
    ):
        return sync_execute(
            """
            SELECT team_id, count(distinct session_id) as count
            FROM (
                SELECT any(team_id) as team_id, session_id
                FROM session_replay_events
                WHERE min_first_timestamp >= %(begin)s AND min_first_timestamp < %(end)s
                GROUP BY session_id
                HAVING (ifNull(argMinMerge(snapshot_source), 'web') == 'mobile') == %(want_mobile)s
                AND max(is_deleted) = 0
            )
            WHERE session_id NOT IN (
                -- we want to exclude sessions that might have events with timestamps
                -- before the period we are interested in
                SELECT DISTINCT session_id
                FROM session_replay_events
                -- begin is the very first instant of the period we are interested in
                -- we assume it is also the very first instant of a day
                -- so we can to subtract 1 second to get the day before
                WHERE min_first_timestamp >= %(previous_begin)s AND min_first_timestamp < %(begin)s
                GROUP BY session_id
            )
            GROUP BY team_id
        """,
            {
                "previous_begin": previous_begin,
                "begin": begin,
                "end": end,
                # Web is the catch-all, not an equality on 'web'. `$snapshot_source` is client-supplied
                # and unvalidated, so the two meters have to partition every session between them.
                "want_mobile": 1 if snapshot_source == "mobile" else 0,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_heatmap_count_in_period(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    # Heatmap interactions (click / rageclick / mousemove / scrolldepth) live in their own
    # `heatmaps` table, never in `events`, so they are invisible to every other counter here.
    # This is measurement-only for now — see the note on UsageReportCounters.heatmap_events_count_in_period.
    with tags_context(product=Product.HEATMAPS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, count() as count
            FROM heatmaps
            WHERE timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_replay_vision_credits_used_in_period(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    # Billed from the ReplayObservationUsage receipt ledger, the same source the in-product quota meter reads.
    return [(row.team_id, row.total) for row in replay_vision_api.credits_used_by_team(begin, end)]


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_replay_vision_observation_count_in_period(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    # Counted from the same ReplayObservationUsage receipt ledger the credits sum over, so it stays consistent.
    return [(row.team_id, row.total) for row in replay_vision_api.observations_billed_by_team(begin, end)]


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_replay_vision_spend_projection(begin: datetime, end: datetime) -> ReplayVisionSpendProjection:
    spend_by_org = replay_vision_api.unreported_spend_by_org(report_cutoff=end)
    scanners: TeamUsageRows = []
    backfills: TeamUsageRows = []
    if not spend_by_org:
        return ReplayVisionSpendProjection(scanner_credits=scanners, backfill_credits=backfills)
    # The projection is org-wide, so each org's value goes on its first billable team only.
    reported_orgs: set[uuid.UUID] = set()
    for team in iter_billable_teams(
        team_fields=("id",), organization_fields=("id",), organization_ids=[str(org_id) for org_id in spend_by_org]
    ):
        if team.organization_id in reported_orgs:
            continue
        reported_orgs.add(team.organization_id)
        spend = spend_by_org[team.organization_id]
        if spend.scanner_credits:
            scanners.append((team.id, spend.scanner_credits))
        if spend.backfill_credits:
            backfills.append((team.id, spend.backfill_credits))
    return ReplayVisionSpendProjection(scanner_credits=scanners, backfill_credits=backfills)


def _replay_vision_spend_projection_rows(begin: datetime, end: datetime) -> dict[str, TeamUsageRows]:
    projection = get_teams_with_replay_vision_spend_projection(begin, end)
    return {
        "teams_with_replay_vision_scanner_projected_credits": projection.scanner_credits,
        "teams_with_replay_vision_backfill_committed_credits": projection.backfill_credits,
    }


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_business_knowledge_usage_in_period(begin: datetime, end: datetime) -> KnowledgeUsageByTeam:
    # Read from the Business Knowledge usage ledger in Postgres, keyed by the canonical team.
    return business_knowledge_api.get_usage_by_team(begin, end)


def _business_knowledge_usage_rows(begin: datetime, end: datetime) -> dict[str, TeamUsageRows]:
    usage = get_teams_with_business_knowledge_usage_in_period(begin, end)
    return {
        "teams_with_business_knowledge_chunks_in_period": usage.chunks,
        "teams_with_business_knowledge_queries_in_period": usage.queries,
    }


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_zero_duration_recording_count_in_period(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    previous_begin = begin - (end - begin)

    with tags_context(product=Product.REPLAY, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, count(distinct session_id) as count
            FROM (
                SELECT any(team_id) as team_id, session_id
                FROM session_replay_events
                WHERE min_first_timestamp >= %(begin)s AND min_first_timestamp < %(end)s
                GROUP BY session_id
                HAVING dateDiff('milliseconds', min(min_first_timestamp), max(max_last_timestamp)) = 0
                AND max(is_deleted) = 0
            )
            WHERE session_id NOT IN (
                -- we want to exclude sessions that might have events with timestamps
                -- before the period we are interested in
                SELECT DISTINCT session_id
                FROM session_replay_events
                -- begin is the very first instant of the period we are interested in
                -- we assume it is also the very first instant of a day
                -- so we can to subtract 1 second to get the day before
                WHERE min_first_timestamp >= %(previous_begin)s AND min_first_timestamp < %(begin)s
                GROUP BY session_id
            )
            GROUP BY team_id
        """,
            {"previous_begin": previous_begin, "begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_mobile_billable_recording_count_in_period(begin: datetime, end: datetime) -> list[tuple[int, int]]:
    """Mobile recordings in the period; the client-reported SDK does not affect billing."""
    previous_begin = begin - (end - begin)

    with tags_context(product=Product.MOBILE_REPLAY, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, count(distinct session_id) as count
            FROM (
                SELECT any(team_id) as team_id, session_id
                FROM session_replay_events
                WHERE min_first_timestamp >= %(begin)s AND min_first_timestamp < %(end)s
                GROUP BY session_id
                HAVING (ifNull(argMinMerge(snapshot_source), 'web') == 'mobile') == 1
                AND max(is_deleted) = 0
            )
            WHERE session_id NOT IN (
                -- we want to exclude sessions that might have events with timestamps
                -- before the period we are interested in
                SELECT DISTINCT session_id
                FROM session_replay_events
                -- begin is the very first instant of the period we are interested in
                -- we assume it is also the very first instant of a day
                -- so we can to subtract 1 second to get the day before
                WHERE min_first_timestamp >= %(previous_begin)s AND min_first_timestamp < %(begin)s
                GROUP BY session_id
            )
            GROUP BY team_id
        """,
            {"previous_begin": previous_begin, "begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_api_queries_metrics(
    begin: datetime,
    end: datetime,
) -> dict[str, list[tuple[int, int]]]:
    # Intentionally uses event_time not query_start_time, the difference between values is on avg 1.5s,
    # the former is part of primary key, the latter not.
    query = f"""
        SELECT JSONExtractInt(log_comment, 'team_id') team_id, count(1) cnt, sum(read_bytes) read_bytes
        FROM clusterAllReplicas({CLICKHOUSE_CLUSTER}, system.query_log)
        WHERE type = 'QueryFinish'
        AND is_initial_query
        AND event_time >= %(begin)s AND event_time < %(end)s
        AND team_id > 0
        AND JSONExtractBool(log_comment, 'chargeable')
        GROUP BY team_id
    """
    with tags_context(
        product=Product.PRODUCT_ANALYTICS,
        feature=Feature.USAGE_REPORT,
        usage_report="get_teams_with_api_queries_metrics",
    ):
        results = sync_execute(
            query,
            {
                "begin": begin,
                "end": end,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )
    result_count: list[tuple[int, int]] = []
    result_read_bytes: list[tuple[int, int]] = []
    for team_id, count, read_bytes in results:
        result_count.append((team_id, count))
        result_read_bytes.append((team_id, read_bytes))
    return {"count": result_count, "read_bytes": result_read_bytes}


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_query_metric(
    begin: datetime,
    end: datetime,
    query_types: Optional[list[str]] = None,
    access_method: str = "",
    metric: Literal["read_bytes", "read_rows", "query_duration_ms"] = "read_bytes",
) -> list[tuple[int, int]]:
    if metric not in ["read_bytes", "read_rows", "query_duration_ms"]:
        # :TRICKY: Inlined into the query below.
        raise ValueError(f"Invalid metric {metric}")

    event_time_end = end + timedelta(hours=6)
    query_types_clause = "AND query_type IN (%(query_types)s)" if query_types and len(query_types) > 0 else ""

    query = f"""
        WITH JSONExtractInt(log_comment, 'team_id') as team_id,
            JSONExtractString(log_comment, 'query_type') as query_type,
            JSONExtractString(log_comment, 'access_method') as access_method
        SELECT team_id, sum({metric}) as count
        FROM clusterAllReplicas({CLICKHOUSE_CLUSTER}, system.query_log)
        WHERE (type = 'QueryFinish' OR type = 'ExceptionWhileProcessing')
        AND is_initial_query = 1
        {query_types_clause}
        -- event_time is part of query_log's primary key; query_start_time preserves billing attribution.
        AND event_time >= %(begin)s AND event_time < %(event_time_end)s
        AND query_start_time >= %(begin)s AND query_start_time < %(end)s
        AND access_method = %(access_method)s
        GROUP BY team_id
    """
    with tags_context(product=Product.PRODUCT_ANALYTICS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            query,
            {
                "begin": begin,
                "end": end,
                "event_time_end": event_time_end,
                "query_types": query_types,
                "access_method": access_method,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_feature_flag_requests_count_in_period(
    begin: datetime, end: datetime, request_type: FlagRequestType
) -> list[tuple[int, int]]:
    # depending on the region, events are stored in different teams
    team_to_query = 1 if get_instance_region() == "EU" else 2
    validity_token = settings.DECIDE_BILLING_ANALYTICS_TOKEN

    target_event = USAGE_EVENT_NAMES[request_type]

    use_new = use_new_events_schema(None)
    count_expr, _ = get_property_string_expr("events", "count", "'count'", "properties", use_new_events_schema=use_new)
    token_expr, _ = get_property_string_expr("events", "token", "'token'", "properties", use_new_events_schema=use_new)

    with tags_context(product=Product.FEATURE_FLAGS, feature=Feature.USAGE_REPORT):
        # nosemgrep: clickhouse-fstring-param-audit - property document/table expressions are internal fragments
        return sync_execute(
            f"""
            SELECT distinct_id as team, sum(toInt64OrZero({count_expr})) as sum
            FROM {events_read_table(use_new)}
            WHERE team_id = %(team_to_query)s AND event=%(target_event)s AND timestamp >= %(begin)s AND timestamp < %(end)s
            AND has([%(validity_token)s], {token_expr})
            GROUP BY team
        """,
            {
                "begin": begin,
                "end": end,
                "team_to_query": team_to_query,
                "validity_token": validity_token,
                "target_event": target_event,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_feature_flag_requests_sdk_breakdown_in_period(
    begin: datetime, end: datetime, request_type: FlagRequestType
) -> list[tuple[int, str, int]]:
    """
    Get per-SDK breakdown of feature flag requests for each team.
    Returns list of (team_id, sdk_name, count) tuples.
    """
    team_to_query = 1 if get_instance_region() == "EU" else 2
    validity_token = settings.DECIDE_BILLING_ANALYTICS_TOKEN

    target_event = USAGE_EVENT_NAMES[request_type]

    use_new = use_new_events_schema(None)
    sdk_breakdown_expr, _ = get_property_string_expr(
        "events", "sdk_breakdown", "'sdk_breakdown'", "properties", use_new_events_schema=use_new
    )
    token_expr, _ = get_property_string_expr("events", "token", "'token'", "properties", use_new_events_schema=use_new)

    with tags_context(product=Product.FEATURE_FLAGS, feature=Feature.USAGE_REPORT):
        # nosemgrep: clickhouse-fstring-param-audit - property document/table expressions are internal fragments
        return sync_execute(
            f"""
            SELECT
                distinct_id as team,
                arrayJoin(JSONExtractKeys({sdk_breakdown_expr})) as sdk,
                sum(JSONExtractInt({sdk_breakdown_expr}, sdk)) as sum
            FROM {events_read_table(use_new)}
            WHERE team_id = %(team_to_query)s
              AND event = %(target_event)s
              AND timestamp >= %(begin)s AND timestamp < %(end)s
              AND has([%(validity_token)s], {token_expr})
              AND {sdk_breakdown_expr} != ''
            GROUP BY team, sdk
        """,
            {
                "begin": begin,
                "end": end,
                "team_to_query": team_to_query,
                "validity_token": validity_token,
                "target_event": target_event,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_survey_responses_count_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    use_new = use_new_events_schema(None)
    survey_id_expr = get_survey_property_string_expr(SurveyEventProperties.SURVEY_ID, use_new_events_schema=use_new)

    # Get survey IDs that are linked to product tours (these are free and shouldn't be billed)
    product_tour_survey_ids = list(
        Survey.objects.filter(product_tour__isnull=False).values_list("id", flat=True).distinct()
    )

    # Construct the subquery for unique event UUIDs
    unique_uuids_subquery = get_unique_survey_event_uuids_sql_subquery(
        base_conditions_sql=[
            "timestamp >= %(begin)s AND timestamp < %(end)s",
        ],
        group_by_prefix_expressions=[
            "team_id",
            survey_id_expr,  # Deduplicate per team_id, per survey_id
        ],
        use_new_events_schema=use_new,
    )

    # Build exclusion clause for product tour surveys
    product_tour_exclusion = ""
    if product_tour_survey_ids:
        product_tour_exclusion = f"AND {survey_id_expr} NOT IN %(product_tour_survey_ids)s"

    query = f"""
        SELECT
            team_id,
            COUNT() as count
        FROM {events_read_table(use_new)}
        WHERE
            event = 'survey sent'
            AND timestamp >= %(begin)s AND timestamp < %(end)s
            AND uuid IN {unique_uuids_subquery}
            {product_tour_exclusion}
        GROUP BY team_id
    """

    params: dict[str, Any] = {"begin": begin, "end": end}
    if product_tour_survey_ids:
        params["product_tour_survey_ids"] = [str(sid) for sid in product_tour_survey_ids]

    with tags_context(product=Product.SURVEYS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            query,
            params,
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_ai_event_count_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    use_new = use_new_events_schema(None)
    verified_expr, _ = get_property_string_expr(
        "events",
        "$ai_gateway_verified",
        "'$ai_gateway_verified'",
        "properties",
        use_new_events_schema=use_new,
    )
    request_id_expr, _ = get_property_string_expr(
        "events",
        "$ai_gateway_request_id",
        "'$ai_gateway_request_id'",
        "properties",
        use_new_events_schema=use_new,
    )

    relay_expr, _ = get_property_string_expr(
        "events",
        "$ai_gateway_relay",
        "'$ai_gateway_relay'",
        "properties",
        use_new_events_schema=use_new,
    )
    trace_id_expr, _ = get_property_string_expr(
        "events",
        "$ai_trace_id",
        "'$ai_trace_id'",
        "properties",
        use_new_events_schema=use_new,
    )
    span_id_expr, _ = get_property_string_expr(
        "events",
        "$ai_span_id",
        "'$ai_span_id'",
        "properties",
        use_new_events_schema=use_new,
    )

    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.USAGE_REPORT):
        # nosemgrep: clickhouse-fstring-param-audit - property document/table expressions are internal fragments
        base_rows = sync_execute(
            f"""
            -- Gateway events are wallet-billed, so exempt them: subtract one per distinct
            -- verified $ai_gateway_request_id (a replayed signature reuses one id, so it's
            -- worth one exemption and the copies stay billable). Both markers are
            -- capture-stamped (#64806), not client-settable; a non-empty request_id is
            -- required so one without it stays billable.
            -- Perf: extract request_id and relay only for verified rows (normally ≈0),
            -- so non-gateway rows pay just the verified-bool extraction, not string
            -- extractions across the full AI event volume.
            SELECT
                team_id,
                    COUNT() - uniqExactIf(request_id, verified AND NOT relay AND request_id != '') AS count,
                max(relay) AS has_verified_relay
            FROM (
                SELECT
                    team_id,
                    {verified_expr} IN ('true', '1') AS verified,
                    if(verified, {request_id_expr}, '') AS request_id,
                    if(verified, {relay_expr}, '') IN ('true', '1') AS relay
                FROM {events_read_table(use_new)}
                WHERE startsWith(event, %(ai_event_prefix)s) AND timestamp >= %(begin)s AND timestamp < %(end)s
            )
            GROUP BY team_id
        """,
            {"begin": begin, "end": end, "ai_event_prefix": AI_EVENT_NAME_PREFIX},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

        base_counts = [(team_id, count) for team_id, count, _ in base_rows]
        relayed_team_ids = [team_id for team_id, _, has_verified_relay in base_rows if has_verified_relay]
        if not relayed_team_ids:
            return base_counts

        # nosemgrep: clickhouse-fstring-param-audit - property document/table expressions are internal fragments
        sponsored_counts = sync_execute(
            f"""
            SELECT
                team_id,
                countIf(
                    entry_kind = 1
                    AND ledger_timestamp >= %(begin)s
                    AND ledger_timestamp < %(end)s
                    AND cumulative_balance >= least(ifNull(previous_minimum, 0), 0)
                ) AS sponsored_count
            FROM (
                SELECT
                    *,
                    min(cumulative_balance) OVER (
                        PARTITION BY team_id, trace_id, allowance_kind
                        ORDER BY ledger_timestamp, entry_kind, entry_id
                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                    ) AS previous_minimum
                FROM (
                    SELECT
                        *,
                        sum(balance_delta) OVER (
                            PARTITION BY team_id, trace_id, allowance_kind
                            ORDER BY ledger_timestamp, entry_kind, entry_id
                            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                        ) AS cumulative_balance
                    FROM (
                        SELECT
                            team_id,
                            trace_id,
                            allowance_kind,
                            sponsor_timestamp - toIntervalSecond(%(backdate_seconds)s) AS ledger_timestamp,
                            0 AS entry_kind,
                            request_id AS entry_id,
                            if(
                                allowance_kind = 0,
                                toInt64(%(trace_allowance)s),
                                toInt64(%(evaluation_allowance)s)
                            ) AS balance_delta
                        FROM (
                            SELECT
                                team_id,
                                trace_id,
                                min(request_id) AS request_id,
                                min(request_sponsor_timestamp) AS sponsor_timestamp
                            FROM (
                                SELECT
                                    team_id,
                                    request_id,
                                    argMin(raw_trace_id, (raw_generation_timestamp, raw_trace_id)) AS trace_id,
                                    min(raw_generation_timestamp) AS request_sponsor_timestamp
                                FROM (
                                    SELECT
                                        team_id,
                                        timestamp AS raw_generation_timestamp,
                                        {verified_expr} IN ('true', '1') AS verified,
                                        {relay_expr} IN ('true', '1') AS relay,
                                        if(verified AND NOT relay, {trace_id_expr}, '') AS raw_trace_id,
                                        if(verified AND NOT relay, {request_id_expr}, '') AS request_id
                                    FROM {events_read_table(use_new)}
                                    WHERE team_id IN %(relayed_team_ids)s
                                      AND event = '$ai_generation'
                                      AND timestamp >= %(sponsor_begin)s AND timestamp < %(sponsor_end)s
                                      AND {verified_expr} IN ('true', '1')
                                      AND {relay_expr} NOT IN ('true', '1')
                                )
                                WHERE verified AND NOT relay AND raw_trace_id != '' AND request_id != ''
                                GROUP BY team_id, request_id
                            )
                            GROUP BY team_id, trace_id
                        )
                        ARRAY JOIN [0, 1] AS allowance_kind
                        UNION ALL
                        SELECT
                            team_id,
                            trace_id,
                            if(event = '$ai_evaluation', 1, 0) AS allowance_kind,
                            relay_timestamp AS ledger_timestamp,
                            1 AS entry_kind,
                            concat(event, '\\0', span_id) AS entry_id,
                            toInt64(-1) AS balance_delta
                        FROM (
                            SELECT
                                team_id,
                                event,
                                min(timestamp) AS relay_timestamp,
                                {verified_expr} IN ('true', '1') AS verified,
                                {relay_expr} IN ('true', '1') AS relay,
                                if(verified AND relay, {trace_id_expr}, '') AS trace_id,
                                if(verified AND relay, {span_id_expr}, '') AS span_id
                            FROM {events_read_table(use_new)}
                            WHERE team_id IN %(relayed_team_ids)s
                              AND startsWith(event, %(ai_event_prefix)s)
                              AND timestamp >= %(relay_begin)s AND timestamp < %(sponsor_end)s
                              AND {verified_expr} IN ('true', '1')
                              AND {relay_expr} IN ('true', '1')
                            GROUP BY team_id, event, verified, relay, trace_id, span_id
                        )
                        WHERE verified AND relay AND trace_id != '' AND span_id != ''
                    )
                )
            )
            GROUP BY team_id
            """,
            {
                "trace_allowance": GATEWAY_SPONSORED_TRACE_EVENTS_PER_TRACE,
                "evaluation_allowance": GATEWAY_SPONSORED_EVALUATIONS_PER_TRACE,
                "backdate_seconds": int(GATEWAY_SPONSORSHIP_BACKDATE.total_seconds()),
                "relayed_team_ids": relayed_team_ids,
                "ai_event_prefix": AI_EVENT_NAME_PREFIX,
                "begin": begin,
                "end": end,
                "sponsor_begin": begin - GATEWAY_SPONSORSHIP_LOOKAROUND,
                "relay_begin": begin - GATEWAY_SPONSORSHIP_LOOKAROUND - GATEWAY_SPONSORSHIP_BACKDATE,
                "sponsor_end": end + GATEWAY_SPONSORSHIP_LOOKAROUND,
            },
            workload=Workload.OFFLINE,
            settings=GATEWAY_SPONSORSHIP_QUERY_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

    sponsored_by_team = dict(sponsored_counts)
    return [(team_id, max(0, count - sponsored_by_team.get(team_id, 0))) for team_id, count in base_counts]


@timed_log()
def get_teams_with_ai_overage_bytes_in_period(begin: datetime, end: datetime) -> TeamUsageRows:
    # No billing meter reads AI overage yet, so a failure reports no overage instead of aborting the usage report and
    # the quota run for every product. Let failures propagate again before billing meters it, or it under-bills.
    try:
        return _query_teams_with_ai_overage_bytes_in_period(begin, end)
    except Exception as err:
        logger.exception("ai_overage_bytes_query_failed")
        capture_exception(err)
        return []


@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def _query_teams_with_ai_overage_bytes_in_period(begin: datetime, end: datetime) -> TeamUsageRows:
    limits = get_ai_event_limits()
    use_new = use_new_events_schema(None)
    event_bytes_expr, _ = get_property_string_expr(
        "events",
        "$ai_event_bytes",
        "'$ai_event_bytes'",
        "properties",
        use_new_events_schema=use_new,
    )

    with tags_context(product=Product.LLM_ANALYTICS, feature=Feature.USAGE_REPORT):
        # nosemgrep: clickhouse-fstring-param-audit - property document/table expressions are internal fragments
        return sync_execute(
            f"""
            SELECT
                team_id,
                sum(
                    greatest(least(toInt64OrZero({event_bytes_expr}), %(max_event_bytes)s), %(included_bytes)s)
                    - %(included_bytes)s
                ) AS overage_bytes
            FROM {events_read_table(use_new)}
            WHERE startsWith(event, %(ai_event_prefix)s) AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
            HAVING overage_bytes > 0
        """,
            {
                "begin": begin,
                "end": end,
                "ai_event_prefix": AI_EVENT_NAME_PREFIX,
                "included_bytes": limits.included_bytes_per_event,
                "max_event_bytes": limits.max_event_bytes_ceiling,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


# PostHog Desktop bills model costs as pure pass-through: no markup
POSTHOG_CODE_COST_MARKUP_PERCENT = 0.0
# Tools excluded from AI billing (traces with only these tools are not billed)
AI_BILLING_EXCLUDED_TOOLS = ["summarize_sessions", "search"]
AI_BILLING_INSTANCE_GROUP_TYPE = "instance"
# Region-to-team mapping for where AI events are stored
CLOUD_REGION_TO_TEAM_ID = {
    "EU": 1,
    "US": 2,
}
CLOUD_REGION_TO_URL = {
    "EU": "https://eu.posthog.com",
    "US": "https://us.posthog.com",
}


UNBILLED_TASK_ORIGIN_PRODUCTS = ("task_analysis", "account_audit")


def get_ai_billing_instance_group_type_index(team_id: int) -> int | None:
    """Resolve the $group_N index that holds the customer cloud URL for the internal AI events team."""
    for mapping in get_group_types_for_team(team_id):
        if mapping.get("group_type") == AI_BILLING_INSTANCE_GROUP_TYPE:
            index = mapping.get("group_type_index")
            return int(index) if index is not None else None
    return None


def build_ai_billing_region_filter(team_id: int, region_url: str) -> dict[str, str] | None:
    instance_group_index = get_ai_billing_instance_group_type_index(team_id)
    if instance_group_index is None:
        return None

    return {"region_group_property": f"$group_{instance_group_index}", "region_url": region_url}


def _get_teams_with_ai_credits_for_products(
    begin: datetime,
    end: datetime,
    *,
    ai_products: list[str],
    usage_report_tag: str,
    product_tag: Product = Product.MAX_AI,
    markup_percent: float = AI_COST_MARKUP_PERCENT,
) -> list[tuple[int, int]]:
    """
    Shared implementation for AI billing credit aggregation, whitelisting on the
    `ai_product` event property — only generations tagged with an `ai_products` value are billed.

    A billable $ai_generation (with positive cost) is billed when its trace is billable OR it has no
    trace. Products that emit a paired $ai_trace (e.g. posthog_ai) are billed only on a billable trace;
    a trace is billable only if it contains tool calls including at least one non-excluded tool. Free
    (non-billable) traces:
        - Traces that only contain 'summarize_sessions' tool calls
        - Traces that only contain 'search' tool calls with kind='docs'

    Products that emit no $ai_trace (e.g. signals, slack_app) have no matching trace, so they are
    billed via the empty-trace fallback.

    We are also performing additional filtering to maintain current trace tool calls and not all messages
    in the ongoing conversation thread (otherwise we might end up billing for traces we would not want to)

    Conversion logic:
    1. Extract $ai_total_cost_usd from billable $ai_generation events
    2. Filter out negative or zero costs (defensive)
    3. Exclude generations from traces with only excluded tool calls
    4. Convert to cents (multiply by 100)
    5. Add markup
    6. Convert 1:1 to credits

    Events are stored in team 1 (EU) or team 2 (US), with the actual team (on which we group by) in properties.
    We filter by the configured `instance` group column, which contains the region URL.
    """
    region = get_instance_region()

    if region is None:
        # In production, we want to fail fast if region is not set
        # In non-production environments (e.g., tests), we can return gracefully
        from posthog.settings import TEST

        if not TEST:
            assert region is not None, "Region must be set in production infrastructure"
        return []

    if region == "DEV":
        # Hosted DEV has no internal team containing AI billing events.
        return []

    if region not in CLOUD_REGION_TO_TEAM_ID or region not in CLOUD_REGION_TO_URL:
        raise ImproperlyConfigured(f"AI credit usage reporting is not configured for CLOUD_DEPLOYMENT={region!r}")

    team_to_query = CLOUD_REGION_TO_TEAM_ID[region]
    region_filter_params = build_ai_billing_region_filter(team_to_query, CLOUD_REGION_TO_URL[region])
    if region_filter_params is None:
        return []

    use_new = use_new_events_schema(None)
    events_table = events_read_table(use_new)
    region_property = region_filter_params["region_group_property"]
    region_expr, _ = get_property_string_expr(
        "events", region_property, f"'{region_property}'", "properties", use_new_events_schema=use_new
    )
    trace_id_expr, _ = get_property_string_expr(
        "events", "$ai_trace_id", "'$ai_trace_id'", "properties", use_new_events_schema=use_new
    )
    output_state_expr, _ = get_property_string_expr("events", "$ai_output_state", "'$ai_output_state'", "properties")
    trace_events_table = events_table
    trace_analysis_id_expr = trace_id_expr
    trace_region_expr = region_expr
    if use_new:
        # Native shared events omit the output state needed to identify free tool calls.
        trace_events_table = AI_EVENTS_TABLE
        trace_analysis_id_expr = "trace_id"
        trace_region_expr = "JSONExtractString(properties, %(region_group_property)s)"
        output_state_expr = "ifNull(output_state, '')"
    customer_team_id_expr, _ = get_property_string_expr(
        "events", "team_id", "'team_id'", "properties", use_new_events_schema=use_new
    )
    total_cost_expr, _ = get_property_string_expr(
        "events", "$ai_total_cost_usd", "'$ai_total_cost_usd'", "properties", use_new_events_schema=use_new
    )
    billable_expr, _ = get_property_string_expr(
        "events", "$ai_billable", "'$ai_billable'", "properties", use_new_events_schema=use_new
    )
    ai_product_expr, _ = get_property_string_expr(
        "events", "ai_product", "'ai_product'", "properties", use_new_events_schema=use_new
    )
    task_origin_expr, _ = get_property_string_expr(
        "events", "task_origin_product", "'task_origin_product'", "properties", use_new_events_schema=use_new
    )

    with tags_context(
        product=product_tag, feature=Feature.USAGE_REPORT, usage_report=usage_report_tag, kind="usage_report"
    ):
        # nosemgrep: clickhouse-fstring-param-audit - property document/table expressions are internal fragments
        results = sync_execute(
            f"""
            WITH trace_analysis AS (
                WITH %(excluded_tools)s AS excluded_tools
                SELECT
                    trace_id,
                    multiIf(
                        length(tool_calls) > 0
                        AND arrayAll(
                            i ->
                                -- tool must be in the excluded list
                                has(excluded_tools, tool_names[i])
                                AND
                                -- if it's search, it must be docs-search
                                if(
                                    tool_names[i] = 'search',
                                    JSONExtractString(JSONExtractRaw(tool_calls[i], 'args'), 'kind') = 'docs',
                                    1
                                ),
                            arrayEnumerate(tool_calls)
                        ),
                        0,  -- all tool calls are excluded → NOT billable
                        1   -- everything else → billable
                    ) AS is_billable
                FROM (
                    SELECT
                        {trace_analysis_id_expr} AS trace_id,
                        arrayFlatten(
                            arrayMap(
                                msg -> JSONExtractArrayRaw(msg, 'tool_calls'),
                                -- Only get messages from current turn (after last human message)
                                arraySlice(
                                    JSONExtractArrayRaw({output_state_expr}, 'messages'),
                                    -- Start from the position after the last human message
                                    arrayLastIndex(
                                        x -> JSONExtractString(x, 'type') = 'human',
                                        JSONExtractArrayRaw({output_state_expr}, 'messages')
                                    ) + 1
                                )
                            )
                        ) AS tool_calls,
                        arrayMap(tc -> JSONExtractString(tc, 'name'), tool_calls) AS tool_names
                    FROM {trace_events_table}
                    PREWHERE
                        -- data inside PostHog project used as ground truth for billing (depends on region)
                        team_id = %(team_to_query)s
                        AND {trace_region_expr} = %(region_url)s
                        AND timestamp >= %(begin)s
                        AND timestamp < %(end)s
                        AND event = '$ai_trace'
                )
            ),
            costs AS (
                SELECT
                    customer_team_id,
                    trace_id,
                    cost_usd
                FROM (
                    SELECT
                        toInt64OrZero({customer_team_id_expr}) AS customer_team_id,
                        {trace_id_expr} AS trace_id,
                        toDecimal32OrNull(
                            {total_cost_expr},
                            5
                        ) AS cost_usd,
                        {billable_expr} IN ('true', '1') AS ai_billable
                    FROM {events_table}
                    PREWHERE
                        -- data inside PostHog project used as ground truth for billing (depends on region)
                        team_id = %(team_to_query)s
                        AND timestamp >= %(begin)s
                        AND timestamp < %(end)s
                        AND event = '$ai_generation'
                    -- Property expressions stay out of PREWHERE (see _get_ai_sub_sdk_event_metric_counts).
                    WHERE
                        {region_expr} = %(region_url)s
                        AND {ai_product_expr} IN %(ai_products)s
                        -- PostHog-funded task origins (e.g. task_analysis runs) are never billed
                        -- to the customer. Events without the property yield '' and pass.
                        AND {task_origin_expr} NOT IN %(unbilled_task_origins)s
                )
                WHERE
                    ai_billable = 1
                    AND cost_usd > 0
            )
            SELECT
                c.customer_team_id AS team,
                toInt64(
                    roundBankers(
                        sum(c.cost_usd * 100 * %(markup_multiplier)s)
                    )
                ) AS ai_credits
            FROM costs c
            LEFT JOIN trace_analysis t ON c.trace_id = t.trace_id
            WHERE
                -- keep rows whose trace is billable, or that have no trace (traceless products bill
                -- on $ai_billable alone, already enforced in the costs CTE). Use empty(), not
                -- IS NULL: join_use_nulls=0 yields '' — not NULL — for an unmatched trace_id.
                t.is_billable = 1 OR empty(t.trace_id)
            GROUP BY
                c.customer_team_id
            HAVING
                ai_credits > 0
            ORDER BY
                ai_credits DESC
            """,
            {
                "team_to_query": team_to_query,
                "begin": begin,
                "end": end,
                "markup_multiplier": 1 + markup_percent,
                "excluded_tools": AI_BILLING_EXCLUDED_TOOLS,
                "ai_products": tuple(ai_products),
                "unbilled_task_origins": UNBILLED_TASK_ORIGIN_PRODUCTS,
                **region_filter_params,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

    return results


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_ai_credits_used_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    """PostHog AI (Max) billing credits — events tagged with an ai_product in POSTHOG_AI_PRODUCTS."""
    return _get_teams_with_ai_credits_for_products(
        begin,
        end,
        ai_products=POSTHOG_AI_PRODUCTS,
        usage_report_tag="ai_credits",
    )


@timed_log()
def get_teams_with_signals_credits_used_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    """Signals billing — a flat credit charge per report whose implementation shipped a PR.

    Outcome-based, not LLM spend: see `products/signals/backend/billing.py`.
    """
    return [(row.team_id, row.credits) for row in signals_billing_credits_by_team(begin, end)]


@timed_log()
def get_teams_with_signals_spend_credits_used_in_period(
    begin: datetime, end: datetime
) -> list[tuple[int, int]]:  # nosemgrep: tuple-return-prefer-dataclass -- counter API rows
    return [(row.team_id, row.credits) for row in signals_spend_billing_credits_by_team(begin, end)]


@timed_log()
def get_teams_with_signals_spend_quota_credits_used_in_period(
    begin: datetime, end: datetime
) -> list[TeamSignalsCredits]:
    return signals_spend_quota_credits_by_team(begin, end)


def get_signals_credited_refund_credits_for_org(
    organization_id: str | uuid.UUID, begin: datetime, end: datetime
) -> int:
    """Credits returned via credited-path signals PR refunds in `[begin, end)` for one org.

    Input to the quota-limiting offset — see `products/signals/backend/billing.py`. Re-exported
    from this posthog-layer module (like the usage query above) because the module boundaries
    allow posthog → products.signals but not ee → products.signals.
    """
    return credited_refund_credits_for_org(organization_id, begin, end)


def get_self_driving_credits_used_in_period_for_orgs(
    organization_ids: Collection[str], begin: datetime, end: datetime
) -> dict[str, int]:
    """Live self-driving credits used in `[begin, end)` for each org, from one read. Orgs with no usage are absent."""
    if not organization_ids:
        return {}
    rows = signals_billing_credits_by_team(begin, end, organization_ids=list(organization_ids))
    if not rows:
        return {}
    team_orgs = dict(Team.objects.filter(id__in=[row.team_id for row in rows]).values_list("id", "organization_id"))
    totals: dict[str, int] = defaultdict(int)
    for row in rows:
        if (organization_id := team_orgs.get(row.team_id)) is not None:
            totals[str(organization_id)] += row.credits
    return dict(totals)


def get_self_driving_credits_used_in_period_for_org(
    organization_id: str | uuid.UUID, begin: datetime, end: datetime, *, spend_billing: bool = False
) -> int:
    """Live self-driving credits used in `[begin, end)` across one org's teams.

    Input to the event-driven quota re-evaluation (`refresh_org_self_driving_quota`), which needs a
    fresher number than the cron-patched `todays_usage`. Re-exported from this posthog-layer
    module for the same boundary reason as the helper above.
    """
    counter = signals_spend_quota_credits_by_team if spend_billing else signals_billing_credits_by_team
    return sum(row.credits for row in counter(begin, end, organization_id=organization_id))


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_posthog_code_credits_used_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    """PostHog Desktop billing credits — only events tagged with ai_product='posthog_code'.

    Billed as pure pass-through of model costs (no markup), unlike PostHog AI's 20%.
    """
    return _get_teams_with_ai_credits_for_products(
        begin,
        end,
        ai_products=POSTHOG_CODE_AI_PRODUCTS,
        usage_report_tag="posthog_code_credits",
        product_tag=Product.POSTHOG_CODE,
        markup_percent=POSTHOG_CODE_COST_MARKUP_PERCENT,
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_task_sandbox_usage_in_period(begin: datetime, end: datetime) -> SandboxUsageByTeam:
    """Raw cloud-sandbox compute per team — wall seconds and resource-seconds of the
    user-attributed window, from the SandboxSession ledger (Postgres, region-local).

    Unpriced: reported for visibility until a sandbox billing model is decided.
    """
    return get_task_sandbox_usage_by_team(begin, end)


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_billable_sandbox_compute_usage_in_period(
    begin: datetime, end: datetime
) -> SandboxComputeUsageByTeam:
    """A rate-card misconfiguration degrades to empty usage rather than aborting quota/report
    runs for every product; anything else (e.g. a transient DB failure) propagates so the
    retry/abort-and-preserve semantics of the sibling billing queries apply.
    """
    try:
        return get_billable_sandbox_compute_usage_by_team(begin, end)
    except ComputeRateCardConfigurationError as err:
        logger.exception("sandbox_compute.usage_report_failed")
        capture_exception(err)
        return SandboxComputeUsageByTeam([], [], [])


def combine_posthog_code_credits(token_credits: int, compute_credits: int) -> int:
    return token_credits + compute_credits


def combine_ai_credits(token_credits: int, compute_credits: int) -> int:
    return token_credits + compute_credits


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_rows_synced_in_period(begin: datetime, end: datetime) -> list:
    return get_rows_synced_by_team(begin, end)


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_free_historical_rows_synced_in_period(begin: datetime, end: datetime) -> list:
    return get_free_historical_rows_synced_by_team(begin, end)


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_rows_exported_in_period(begin: datetime, end: datetime) -> list:
    return [
        {"team_id": row.team_id, "total": row.total}
        for row in batch_exports_api.get_teams_with_billable_rows_exported(begin, end)
    ]


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_active_external_data_schemas_in_period() -> list:
    # get all external data schemas that are running or completed at run time
    return list(
        ExternalDataSchema.objects.filter(
            status__in=[
                ExternalDataSchemaStatus.RUNNING,
                ExternalDataSchemaStatus.COMPLETED,
            ]
        )
        .values("team_id")
        .annotate(total=Count("id"))
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_active_batch_exports_in_period() -> list:
    return [
        {"team_id": row.team_id, "total": row.total} for row in batch_exports_api.get_teams_with_active_batch_exports()
    ]


def get_teams_with_dashboard_count(count: DashboardUsageCount) -> list[dict[str, int]]:
    return [
        {"team_id": team_id, "total": total}
        for team_id, total in dashboards_api.dashboard_counts_by_team(count).items()
    ]


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_dwh_tables_storage_in_s3() -> list:
    return list(
        DataWarehouseTable.objects.filter(
            ~Q(deleted=True),
            size_in_s3_mib__isnull=False,
            external_data_source_id__isnull=False,
        )
        .values("team_id")
        .annotate(total=Sum("size_in_s3_mib"))
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_dwh_mat_views_storage_in_s3() -> list:
    return list(
        DataWarehouseSavedQuery.objects.filter(
            ~Q(deleted=True),
            ~Q(table__deleted=True),
            table__isnull=False,
            table__size_in_s3_mib__isnull=False,
        )
        .values("team_id")
        .annotate(total=Sum("table__size_in_s3_mib"))
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_dwh_total_storage_in_s3() -> list:
    return list(
        DataWarehouseTable.objects.filter(~Q(deleted=True), size_in_s3_mib__isnull=False)
        .values("team_id")
        .annotate(total=Sum("size_in_s3_mib"))
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_exceptions_captured_in_period(
    begin: datetime,
    end: datetime,
) -> tuple[dict[str, list[list[int]]], list[list[int]]]:
    use_new = use_new_events_schema(None)
    # Check if $lib is materialized
    lib_expression, _ = get_property_string_expr(
        "events", "$lib", "'$lib'", "properties", use_new_events_schema=use_new
    )

    with tags_context(product=Product.ERROR_TRACKING, feature=Feature.USAGE_REPORT):
        # nosemgrep: clickhouse-fstring-param-audit - lib_expression from internal materialized column helper
        results = sync_execute(
            f"""
            SELECT
                team_id,
                multiIf(
                    {lib_expression} = 'web', 'web',
                    {lib_expression} = 'js', 'web_lite',
                    {lib_expression} = 'posthog-node', 'node',
                    {lib_expression} = 'posthog-edge', 'node',
                    {lib_expression} = 'posthog-android', 'android',
                    {lib_expression} = 'posthog-flutter', 'flutter',
                    {lib_expression} = 'posthog-ios', 'ios',
                    {lib_expression} = 'posthog-go', 'go',
                    {lib_expression} = 'posthog-java', 'java',
                    {lib_expression} = 'posthog-server', 'java',
                    {lib_expression} = 'posthog-react-native', 'react_native',
                    {lib_expression} = 'posthog-ruby', 'ruby',
                    {lib_expression} = 'posthog-python', 'python',
                    'unknown'
                ) AS library,
                count(1) as total
            FROM {events_read_table(use_new)}
            WHERE event = '$exception' AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id, library
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

    library_totals: dict[str, list[list[int]]] = {
        "web": [],
        "web_lite": [],
        "node": [],
        "android": [],
        "flutter": [],
        "ios": [],
        "go": [],
        "java": [],
        "react_native": [],
        "ruby": [],
        "python": [],
        "unknown": [],
    }
    team_totals: dict[int, int] = defaultdict(int)

    for team_id, library, total in results:
        library_totals[library].append([team_id, total])
        team_totals[team_id] += total

    team_totals_list = [[team_id, total] for team_id, total in team_totals.items()]
    return library_totals, team_totals_list


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_hog_function_calls_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.PIPELINE_DESTINATIONS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_function' AND metric_name IN ('succeeded','failed') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id, metric_name
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_hog_function_fetch_calls_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.PIPELINE_DESTINATIONS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_function' AND metric_name IN ('fetch') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id, metric_name
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_cdp_billable_invocations_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.PIPELINE_DESTINATIONS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_function' AND metric_name IN ('billable_invocation') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_recording_bytes_in_period(
    begin: datetime, end: datetime, snapshot_source: Literal["mobile", "web"] = "web"
) -> list[tuple[int, int]]:
    previous_begin = begin - (end - begin)

    with tags_context(
        product=Product.MOBILE_REPLAY if snapshot_source == "mobile" else Product.REPLAY,
        feature=Feature.USAGE_REPORT,
    ):
        return sync_execute(
            """
            SELECT team_id, sum(total_size) as bytes
            FROM (
                SELECT any(team_id) as team_id, session_id, sum(size) as total_size
                FROM session_replay_events
                WHERE min_first_timestamp >= %(begin)s AND min_first_timestamp < %(end)s
                GROUP BY session_id
                HAVING (ifNull(argMinMerge(snapshot_source), 'web') == 'mobile') == %(want_mobile)s
                AND max(is_deleted) = 0
            )
            WHERE session_id NOT IN (
                -- we want to exclude sessions that might have events with timestamps
                -- before the period we are interested in
                SELECT DISTINCT session_id
                FROM session_replay_events
                -- begin is the very first instant of the period we are interested in
                -- we assume it is also the very first instant of a day
                -- so we can to subtract 1 second to get the day before
                WHERE min_first_timestamp >= %(previous_begin)s AND min_first_timestamp < %(begin)s
                GROUP BY session_id
            )
            GROUP BY team_id
        """,
            {
                "previous_begin": previous_begin,
                "begin": begin,
                "end": end,
                # Web is the catch-all, not an equality on 'web'. `$snapshot_source` is client-supplied
                # and unvalidated, so the two meters have to partition every session between them.
                "want_mobile": 1 if snapshot_source == "mobile" else 0,
            },
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_active_hog_destinations_in_period() -> list:
    return list(
        HogFunction.objects.filter(
            type=HogFunctionType.DESTINATION,
            enabled=True,
            deleted=False,
        )
        .values("team_id")
        .annotate(total=Count("id"))
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_active_hog_transformations_in_period() -> list:
    return list(
        HogFunction.objects.filter(
            type=HogFunctionType.TRANSFORMATION,
            enabled=True,
            deleted=False,
        )
        .values("team_id")
        .annotate(total=Count("id"))
    )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_workflow_emails_sent_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.WORKFLOWS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_flow' AND metric_name IN ('billable_invocation') AND metric_kind IN ('email') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_workflow_transactional_emails_sent_in_period(
    begin: datetime,
    end: datetime,
) -> TeamUsageRows:
    # Every transactional workflow bills its email under the same step id, which outlives a deleted workflow.
    with tags_context(product=Product.WORKFLOWS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_flow' AND instance_id = %(email_action_id)s AND metric_name IN ('billable_invocation') AND metric_kind IN ('email') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end, "email_action_id": TRANSACTIONAL_EMAIL_ACTION_ID},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_workflow_push_sent_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.WORKFLOWS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_flow' AND metric_name IN ('billable_invocation') AND metric_kind IN ('push') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_workflow_sms_sent_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.WORKFLOWS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_flow' AND metric_name IN ('billable_invocation') AND metric_kind IN ('sms') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_workflow_billable_invocations_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.WORKFLOWS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='hog_flow' AND metric_name IN ('billable_invocation') AND metric_kind IN ('fetch', 'push') AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_logs_bytes_in_period(
    begin: datetime,
    end: datetime,
) -> list[tuple[int, int]]:
    with tags_context(product=Product.LOGS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='logs' AND metric_name='bytes_ingested' AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_logs_retention_bytes_in_period(
    begin: datetime,
    end: datetime,
) -> dict[str, list[tuple[int, int]]]:
    """
    Returns log bytes ingested under each retention tier (14d/30d/90d), grouped by team.

    The consumer emits a per-tier `bytes_ingested_retention_{14,30,90}d` metric into `app_metrics2`.
    Keyed by the tier suffix on `UsageReportCounters` (`14d`, `30d`, `90d`); each value is a list of
    `(team_id, count)` tuples for `convert_team_usage_rows_to_dict`. Runs beside `retention_byte_days`
    (`get_teams_with_logs_retention_byte_days_in_period`) until billing leaves fixed tiers.
    """
    with tags_context(product=Product.LOGS, feature=Feature.USAGE_REPORT):
        rows = sync_execute(
            """
            SELECT team_id, metric_name, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='logs'
              AND metric_name IN (
                  'bytes_ingested_retention_14d', 'bytes_ingested_retention_30d', 'bytes_ingested_retention_90d'
              )
              AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id, metric_name
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

    by_tier: dict[str, list[tuple[int, int]]] = {"14d": [], "30d": [], "90d": []}
    for team_id, metric_name, count in rows:
        suffix = metric_name.removeprefix("bytes_ingested_retention_")
        if suffix in by_tier:
            by_tier[suffix].append((team_id, count))
    return by_tier


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_logs_retention_byte_days_in_period(
    begin: datetime,
    end: datetime,
) -> TeamUsageRows:
    """
    Returns byte-days of log retention grouped by team: ingested bytes weighted by retention days.

    The consumer emits `retention_byte_days` into `app_metrics2` only for teams on a non-default
    retention; default-retention teams emit nothing, so their storage is billed through
    `bytes_ingested` alone. Each flush writes one row per 30-day month of retention
    (`bytes_ingested * 30`), dated at the start of that month, so future rows land in the period
    their month starts in and each month of storage bills when it starts. Summed over the period it
    is the storage-duration of the logs kept beyond the default, not of all logs. Each
    `(team_id, count)` tuple is ready for `convert_team_usage_rows_to_dict`.
    """
    with tags_context(product=Product.LOGS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='logs' AND metric_name='retention_byte_days' AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_logs_records_in_period(
    begin: datetime,
    end: datetime,
) -> TeamUsageRows:
    with tags_context(product=Product.LOGS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='logs' AND metric_name='records_ingested' AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id
        """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_logs_distinct_patterns_in_period(
    begin: datetime,
    end: datetime,
) -> TeamUsageRows:
    """
    Returns the number of distinct log patterns each team sent in the period.

    Reads the `logs_pattern_buckets` rollup, never raw logs. A pattern only means the same shape
    within one masker version, so each team counts the patterns of the latest `pattern_version` it
    sent in the period. A period that spans a masker change counts only the newer version's
    patterns, which undercounts that one day instead of counting each shape twice.

    `uniq` keeps memory bounded for a team that emits a very large number of shapes. It is exact
    for small counts, which is where a test ping and real usage differ.
    """
    with tags_context(product=Product.LOGS, feature=Feature.USAGE_REPORT):
        return sync_execute(
            """
            SELECT team_id, argMax(patterns, pattern_version) AS count
            FROM (
                SELECT team_id, pattern_version, uniq(pattern) AS patterns
                FROM logs_pattern_buckets_distributed
                WHERE time_bucket >= %(begin)s AND time_bucket < %(end)s
                GROUP BY team_id, pattern_version
            )
            GROUP BY team_id
            """,
            {"begin": begin, "end": end},
            workload=Workload.LOGS,
            settings=CH_BILLING_SETTINGS,
        )


# Maps the `telemetry.sdk.name` resource attribute (the SDK identifier, set on every log record) to
# the report field suffix used in `UsageReportCounters` / `_get_all_usage_data` keys. posthog-js sets
# `web`; posthog-rails sets `posthog-ruby`; the mobile SDKs set their package name.
SDK_TELEMETRY_NAMES: dict[str, str] = {
    "web": "web",
    "posthog-ios": "ios",
    "posthog-react-native": "react_native",
    "posthog-android": "android",
    "posthog-flutter": "flutter",
    "posthog-ruby": "ruby",
}


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_sdk_logs_records_in_period(
    begin: datetime,
    end: datetime,
    team_ids_with_logs: list[int],
) -> dict[str, list[tuple[int, int]]]:
    """
    Returns log record counts grouped by team and PostHog SDK, for the given period.

    The result is keyed by the short SDK suffix used on `UsageReportCounters`
    (the values of `SDK_TELEMETRY_NAMES` — `web`, `ios`, `react_native`,
    `android`, `flutter`, `ruby`); each value is a list of `(team_id, count)`
    tuples ready for `convert_team_usage_rows_to_dict`.

    `team_ids_with_logs` must be the team_ids that produced any log records in the same period
    (typically the result of `get_teams_with_logs_records_in_period`). The resource index narrows the
    scan to matching resources before reading the `resource_attributes` map to reduce scanned bytes.
    Raw rows still determine the counts and exact time bounds.
    If the input is empty, the query is skipped.

    NB: query the physical `logs_distributed` table, not `logs`. `logs` is the HogQL table alias and
    only resolves inside HogQL (`parse_select`); raw `sync_execute` runs ClickHouse SQL directly, where
    no `logs` table exists — using it fails the whole usage-report run (see PR #60611 revert).
    """
    if not team_ids_with_logs:
        return {suffix: [] for suffix in SDK_TELEMETRY_NAMES.values()}

    with tags_context(product=Product.LOGS, feature=Feature.USAGE_REPORT):
        rows = sync_execute(
            """
            SELECT
                team_id,
                resource_attributes['telemetry.sdk.name'] AS sdk_name,
                count() AS count
            FROM logs_distributed
            PREWHERE (team_id, resource_fingerprint) GLOBAL IN (
                SELECT team_id, resource_fingerprint
                FROM log_attributes_distributed
                WHERE team_id IN %(team_ids)s
                  AND attribute_type = 'resource'
                  AND attribute_key = 'telemetry.sdk.name'
                  AND attribute_value IN %(sdk_names)s
                  AND time_bucket >= toStartOfInterval(toDateTime(%(begin)s), INTERVAL 10 MINUTE)
                  AND time_bucket <= toStartOfInterval(toDateTime(%(end)s), INTERVAL 10 MINUTE)
                GROUP BY team_id, resource_fingerprint
            )
            WHERE team_id IN %(team_ids)s
              AND timestamp >= %(begin)s
              AND timestamp < %(end)s
              AND resource_attributes['telemetry.sdk.name'] IN %(sdk_names)s
            GROUP BY team_id, sdk_name
            """,
            {
                "team_ids": team_ids_with_logs,
                "begin": begin,
                "end": end,
                "sdk_names": list(SDK_TELEMETRY_NAMES.keys()),
            },
            workload=Workload.LOGS,
            settings=CH_BILLING_SETTINGS,
        )

    by_sdk: dict[str, list[tuple[int, int]]] = {suffix: [] for suffix in SDK_TELEMETRY_NAMES.values()}
    for team_id, sdk_name, count in rows:
        suffix = SDK_TELEMETRY_NAMES.get(sdk_name)
        if suffix is not None:
            by_sdk[suffix].append((team_id, count))
    return by_sdk


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_apm_tracing_usage_in_period(
    begin: datetime,
    end: datetime,
) -> dict[str, list[tuple[int, int]]]:
    """
    Returns Distributed Tracing (APM) ingested bytes and span counts per team for the period,
    keyed by `bytes` / `spans`; each value is a list of `(team_id, count)` tuples ready for
    `convert_team_usage_rows_to_dict`.

    The traces ingestion consumer subclasses the logs consumer, so it emits the same
    pre-aggregated `app_metrics2` counters under `app_source='traces'`. A span is one record,
    so `records_ingested` is the span count.
    """
    with tags_context(product=Product.TRACING, feature=Feature.USAGE_REPORT):
        rows = sync_execute(
            """
            SELECT team_id, metric_name, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='traces'
              AND metric_name IN ('bytes_ingested', 'records_ingested')
              AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id, metric_name
            """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

    key_by_metric = {"bytes_ingested": "bytes", "records_ingested": "spans"}
    usage: dict[str, list[tuple[int, int]]] = {"bytes": [], "spans": []}
    for team_id, metric_name, count in rows:
        usage[key_by_metric[metric_name]].append((team_id, count))
    return usage


@timed_log()
@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def get_teams_with_metrics_usage_in_period(
    begin: datetime,
    end: datetime,
    # nosemgrep: tuple-return-prefer-dataclass -- (team_id, count) rows are the shared usage-report contract consumed by convert_team_usage_rows_to_dict, like the logs and traces functions above.
) -> dict[str, list[tuple[int, int]]]:
    """
    Returns Metrics (OTel) ingested bytes and record counts per team for the period,
    keyed by `bytes` / `records`; each value is a list of `(team_id, count)` tuples ready
    for `convert_team_usage_rows_to_dict`.

    The metrics ingestion consumer emits the same pre-aggregated `app_metrics2` counters
    as logs and traces, under `app_source='metrics'`.
    """
    with tags_context(product=Product.METRICS, feature=Feature.USAGE_REPORT):
        rows = sync_execute(
            """
            SELECT team_id, metric_name, SUM(count) as count
            FROM app_metrics2
            WHERE app_source='metrics'
              AND metric_name IN ('bytes_ingested', 'records_ingested')
              AND timestamp >= %(begin)s AND timestamp < %(end)s
            GROUP BY team_id, metric_name
            """,
            {"begin": begin, "end": end},
            workload=Workload.OFFLINE,
            settings=CH_BILLING_SETTINGS,
            ch_user=ClickHouseUser.BILLING,
        )

    key_by_metric = {"bytes_ingested": "bytes", "records_ingested": "records"}
    usage: dict[str, list[tuple[int, int]]] = {"bytes": [], "records": []}
    for team_id, metric_name, count in rows:
        usage[key_by_metric[metric_name]].append((team_id, count))
    return usage


def _trim_oversize_usage_report_payload(full_report_dict: dict[str, Any]) -> dict[str, Any]:
    """Drop the per-team breakdown when the serialized report would exceed Kafka's
    message size limit, so the org-level roll-up still makes it through ingestion.

    Returns the original dict when no trimming is needed. The trimmed copy keeps
    `team_count` and every org-level counter intact and sets
    `teams_omitted_due_to_size=True` so downstream consumers can detect the drop.
    """
    if len(json.dumps(full_report_dict, default=str)) <= MAX_USAGE_REPORT_PAYLOAD_BYTES:
        return full_report_dict
    return {**full_report_dict, "teams": {}, "teams_omitted_due_to_size": True}


@shared_task(**USAGE_REPORT_TASK_KWARGS, max_retries=3)
@skip_team_scope_audit
def capture_report(
    *,
    organization_id: Optional[str] = None,
    full_report_dict: dict[str, Any],
    at_date: Optional[str] = None,
) -> None:
    if not organization_id:
        raise ValueError("Organization_id must be provided")

    pha_client = get_ph_client(sync_mode=True, max_retries=SYNC_SEND_MAX_RETRIES, timeout=SYNC_SEND_TIMEOUT_SECONDS)

    try:
        capture_event(
            pha_client=pha_client,
            name="organization usage report",
            organization_id=organization_id,
            properties=_trim_oversize_usage_report_payload(full_report_dict),
            timestamp=at_date,
        )
    except Exception as err:
        logger.exception(
            f"UsageReport sent to PostHog for organization {organization_id} failed: {str(err)}",
        )
        capture_event(
            pha_client=pha_client,
            name="organization usage report failure",
            organization_id=organization_id,
            properties={"error": str(err)},
        )

    # Update organization group properties so they can be used for email campaigns
    group_properties: dict[str, Any] = {
        "member_count": full_report_dict.get("organization_user_count", 0),
        "project_count": full_report_dict.get("team_count", 0),
        "dashboard_count": full_report_dict.get("dashboard_count", 0),
        "ff_count": full_report_dict.get("ff_count", 0),
        "survey_count": full_report_dict.get("survey_count", 0),
    }
    # Flags target orgs that send logs or traces. Set only when true, so a quiet day keeps the org targeted.
    if full_report_dict.get("logs_records_in_period", 0) or full_report_dict.get("apm_tracing_spans_in_period", 0):
        group_properties["sends_logs_or_traces"] = True
    try:
        pha_client.group_identify(
            group_type="organization",
            group_key=organization_id,
            properties=group_properties,
        )
    except Exception as err:
        logger.exception(
            f"Failed to update organization group properties for {organization_id}: {str(err)}",
        )

    # Workflows cohorts filter on these billing properties. Set them on every member of the
    # organization, because a member without the property falls out of the filter.
    per_person_properties = {
        "has_non_zero_usage": full_report_dict.get("has_non_zero_usage"),
    }

    for membership in OrganizationMembership.objects.filter(organization_id=organization_id).select_related("user"):
        distinct_id = membership.user.distinct_id
        if not distinct_id:
            continue

        try:
            capture_event(
                pha_client=pha_client,
                name="organization usage report per person",
                organization_id=organization_id,
                distinct_id=distinct_id,
                properties={
                    **per_person_properties,
                    "org_membership_level": membership.get_level_display(),
                    "role_at_organization": membership.user.role_at_organization or "",
                },
                timestamp=at_date,
            )
        except Exception as err:
            logger.exception(
                f"UsageReport sent to PostHog for user {distinct_id} in organization {organization_id} failed: {str(err)}",
            )
            capture_exception(err, {"distinct_id": distinct_id, "organization_id": organization_id})


# extend this with future usage based products
def has_non_zero_usage(report: UsageReportCounters) -> bool:
    return (
        report.event_count_in_period > 0
        or report.enhanced_persons_event_count_in_period > 0
        or report.recording_count_in_period > 0
        or report.mobile_recording_count_in_period > 0
        or report.decide_requests_count_in_period > 0
        or report.local_evaluation_requests_count_in_period > 0
        or report.local_evaluation_not_modified_requests_count_in_period > 0
        or report.survey_responses_count_in_period > 0
        or report.rows_synced_in_period > 0
        or report.free_historical_rows_synced_in_period > 0
        or report.cdp_billable_invocations_in_period > 0
        or report.rows_exported_in_period > 0
        or report.exceptions_captured_in_period > 0
        or report.ai_event_count_in_period > 0
        or report.ai_overage_bytes_in_period > 0
        or report.mcp_event_count_in_period > 0
        or report.business_knowledge_chunks_in_period > 0
        or report.business_knowledge_queries_in_period > 0
        or report.ai_credits_used_in_period > 0
        or report.signals_credits_used_in_period > 0
        or report.signals_spend_credits_used_in_period > 0
        or report.posthog_code_credits_used_in_period > 0
        or report.task_sandbox_seconds_in_period > 0
        or report.logs_bytes_in_period > 0
        or report.logs_retention_mb_days_in_period > 0
        or report.apm_tracing_bytes_in_period > 0
        or report.metrics_records_in_period > 0
        or report.workflow_emails_sent_in_period > 0
        or report.workflow_push_sent_in_period > 0
        or report.workflow_sms_sent_in_period > 0
        or report.workflow_billable_invocations_in_period > 0
        or report.replay_vision_credits_used_in_period > 0
        or (isinstance(report, OrgReport) and any(getattr(report, key) for key in AI_GATEWAY_USAGE_KEYS))
    )


def convert_team_usage_rows_to_dict(
    rows: list[Union[dict, tuple[int, int]]],
) -> dict[int, int]:
    team_id_map = {}
    for row in rows:
        if isinstance(row, dict) and "team_id" in row:
            # Some queries return a dict with team_id and total
            team_id_map[row["team_id"]] = row["total"]
        else:
            # Others are just a tuple with team_id and total
            team_id_map[int(row[0])] = row[1]
    return team_id_map


@frozen
class _UsageRecordRow:
    team_id: int
    organization_id: str
    usage_key: str
    unit: str
    quantity: int


@retry(tries=QUERY_RETRIES, delay=QUERY_RETRY_DELAY, backoff=QUERY_RETRY_BACKOFF)
def _query_usage_records(
    period: DayRange, usage_keys: tuple[str, ...], caller: UsageCounterCaller
) -> list[_UsageRecordRow]:
    with tags_context(product=Product.BILLING, feature=Feature.USAGE_REPORT, usage_report=f"{caller}_usage_counters"):
        rows = sync_execute(
            """
            SELECT team_id, organization_id, usage_key, unit, sum(quantity)
            FROM billing_usage_records FINAL
            WHERE timestamp >= %(begin)s AND timestamp < %(end)s
              AND usage_key IN %(usage_keys)s
            GROUP BY team_id, organization_id, usage_key, unit
            """,
            {"begin": period.start, "end": period.end, "usage_keys": usage_keys},
            workload=Workload.OFFLINE,
            ch_user=ClickHouseUser.BILLING,
            settings={**CH_BILLING_SETTINGS, "do_not_merge_across_partitions_select_final": 1},
        )
    return [
        _UsageRecordRow(team_id=team_id, organization_id=str(org_id), usage_key=key, unit=unit, quantity=quantity)
        for team_id, org_id, key, unit, quantity in rows
    ]


@timed_log()
def get_usage_records_in_period(
    period: DayRange, usage_keys: tuple[str, ...], caller: UsageCounterCaller
) -> UsageRecordTotals:
    # Validation runs outside the retried query, because a bad window or unit fails the same way on every attempt.
    validate_usage_record_window(period)
    rows = _query_usage_records(period, usage_keys, caller)
    errors = {
        row.usage_key: f"Unexpected unit {row.unit!r} for usage key {row.usage_key!r}; expected {RECORD_USAGE_UNITS[row.usage_key]!r}"
        for row in rows
        if row.unit != RECORD_USAGE_UNITS[row.usage_key]
    }
    return UsageRecordTotals(
        totals=[
            UsageRecordTotal(
                team_id=row.team_id, organization_id=row.organization_id, usage_key=row.usage_key, quantity=row.quantity
            )
            for row in rows
            if row.usage_key not in errors
        ],
        errors=errors,
    )


def _get_all_usage_data(period_start: datetime, period_end: datetime) -> dict[str, Any]:
    """
    Gets all usage data for the specified period. Clickhouse is good at counting things so
    we count across all teams rather than doing it one by one
    """

    counter_report = UsageCounterService().fetch_report(DayRange(start=period_start, end=period_end))
    all_metrics = get_all_event_metrics_in_period(period_start, period_end)
    api_queries_usage = get_teams_with_api_queries_metrics(period_start, period_end)
    logs_records_rows = get_teams_with_logs_records_in_period(period_start, period_end)
    team_ids_with_logs = [int(row[0]) for row in logs_records_rows]
    sdk_logs_by_suffix = get_teams_with_sdk_logs_records_in_period(
        period_start, period_end, team_ids_with_logs=team_ids_with_logs
    )
    apm_tracing_usage = get_teams_with_apm_tracing_usage_in_period(period_start, period_end)
    metrics_usage = get_teams_with_metrics_usage_in_period(period_start, period_end)
    task_sandbox_usage = get_teams_with_task_sandbox_usage_in_period(period_start, period_end)

    return {
        **counter_report.counts,
        "teams_with_event_count_with_groups_in_period": get_teams_with_event_count_with_groups_in_period(
            period_start, period_end, count_distinct=True
        ),
        "teams_with_event_count_from_helicone_in_period": all_metrics["helicone_events"],
        "teams_with_event_count_from_langfuse_in_period": all_metrics["langfuse_events"],
        "teams_with_event_count_from_keywords_ai_in_period": all_metrics["keywords_ai_events"],
        "teams_with_event_count_from_traceloop_in_period": all_metrics["traceloop_events"],
        "teams_with_web_events_count_in_period": all_metrics["web_events"],
        "teams_with_web_lite_events_count_in_period": all_metrics["web_lite_events"],
        "teams_with_node_events_count_in_period": all_metrics["node_events"],
        "teams_with_node_mcp_events_count_in_period": all_metrics["node_mcp_events"],
        "teams_with_python_mcp_events_count_in_period": all_metrics["python_mcp_events"],
        "teams_with_rust_mcp_events_count_in_period": all_metrics["rust_mcp_events"],
        "teams_with_go_mcp_events_count_in_period": all_metrics["go_mcp_events"],
        "teams_with_ruby_mcp_events_count_in_period": all_metrics["ruby_mcp_events"],
        "teams_with_web_mcp_events_count_in_period": all_metrics["web_mcp_events"],
        "teams_with_mcp_tool_call_events_count_in_period": all_metrics["mcp_tool_call_events"],
        "teams_with_mcp_missing_capability_events_count_in_period": all_metrics["mcp_missing_capability_events"],
        "teams_with_mcp_initialize_events_count_in_period": all_metrics["mcp_initialize_events"],
        "teams_with_mcp_tools_list_events_count_in_period": all_metrics["mcp_tools_list_events"],
        "teams_with_mcp_resource_read_events_count_in_period": all_metrics["mcp_resource_read_events"],
        "teams_with_mcp_resources_list_events_count_in_period": all_metrics["mcp_resources_list_events"],
        "teams_with_mcp_prompt_get_events_count_in_period": all_metrics["mcp_prompt_get_events"],
        "teams_with_mcp_prompts_list_events_count_in_period": all_metrics["mcp_prompts_list_events"],
        **{f"teams_with_{metric}_count_in_period": all_metrics[metric] for metric in MCP_TOOL_CALL_QUALITY_METRICS},
        "teams_with_openclaw_events_count_in_period": all_metrics["openclaw_events"],
        "teams_with_opencode_events_count_in_period": all_metrics["opencode_events"],
        "teams_with_posthog_pi_events_count_in_period": all_metrics["posthog_pi_events"],
        "teams_with_posthog_ai_events_count_in_period": all_metrics["posthog_ai_events"],
        "teams_with_posthog_python_ai_events_count_in_period": all_metrics["posthog_python_ai_events"],
        "teams_with_posthog_dotnet_ai_events_count_in_period": all_metrics["posthog_dotnet_ai_events"],
        "teams_with_edge_events_count_in_period": all_metrics["edge_events"],
        "teams_with_convex_events_count_in_period": all_metrics["convex_events"],
        "teams_with_android_events_count_in_period": all_metrics["android_events"],
        "teams_with_kmp_events_count_in_period": all_metrics["kmp_events"],
        "teams_with_flutter_events_count_in_period": all_metrics["flutter_events"],
        "teams_with_ios_events_count_in_period": all_metrics["ios_events"],
        "teams_with_go_events_count_in_period": all_metrics["go_events"],
        "teams_with_java_events_count_in_period": all_metrics["java_events"],
        "teams_with_react_native_events_count_in_period": all_metrics["react_native_events"],
        "teams_with_ruby_events_count_in_period": all_metrics["ruby_events"],
        "teams_with_python_events_count_in_period": all_metrics["python_events"],
        "teams_with_php_events_count_in_period": all_metrics["php_events"],
        "teams_with_laravel_events_count_in_period": all_metrics["laravel_events"],
        "teams_with_dotnet_events_count_in_period": all_metrics["dotnet_events"],
        "teams_with_elixir_events_count_in_period": all_metrics["elixir_events"],
        "teams_with_unity_events_count_in_period": all_metrics["unity_events"],
        "teams_with_godot_events_count_in_period": all_metrics["godot_events"],
        "teams_with_unreal_events_count_in_period": all_metrics["unreal_events"],
        "teams_with_roblox_events_count_in_period": all_metrics["roblox_events"],
        "teams_with_rust_events_count_in_period": all_metrics["rust_events"],
        "teams_with_rust_ffi_events_count_in_period": all_metrics["rust_ffi_events"],
        "teams_with_electron_events_count_in_period": all_metrics["electron_events"],
        "teams_with_heatmap_count_in_period": get_teams_with_heatmap_count_in_period(period_start, period_end),
        "teams_with_zero_duration_recording_count_in_period": get_teams_with_zero_duration_recording_count_in_period(
            period_start, period_end
        ),
        "teams_with_recording_bytes_in_period": get_teams_with_recording_bytes_in_period(
            period_start, period_end, snapshot_source="web"
        ),
        "teams_with_mobile_recording_bytes_in_period": get_teams_with_recording_bytes_in_period(
            period_start, period_end, snapshot_source="mobile"
        ),
        "teams_with_replay_vision_observation_count_in_period": get_teams_with_replay_vision_observation_count_in_period(
            period_start, period_end
        ),
        "teams_with_group_types_total": count_group_type_mappings_per_team(),
        "teams_with_dashboard_count": get_teams_with_dashboard_count(DashboardUsageCount.ALL),
        "teams_with_dashboard_template_count": get_teams_with_dashboard_count(DashboardUsageCount.FROM_TEMPLATE),
        "teams_with_dashboard_shared_count": get_teams_with_dashboard_count(DashboardUsageCount.SHARED),
        "teams_with_dashboard_tagged_count": get_teams_with_dashboard_count(DashboardUsageCount.TAGGED),
        "teams_with_ff_count": list(
            FeatureFlag.objects.values("team_id").annotate(total=Count("id")).order_by("team_id")
        ),
        "teams_with_survey_count": list(
            Survey.objects.values("team_id").annotate(total=Count("id")).order_by("team_id")
        ),
        "teams_with_ff_active_count": list(
            FeatureFlag.objects.filter(active=True).values("team_id").annotate(total=Count("id")).order_by("team_id")
        ),
        "teams_with_replay_vision_scanner_count": replay_vision_api.scanner_count_by_team(),
        "teams_with_replay_vision_scanner_active_count": replay_vision_api.enabled_scanner_count_by_team(),
        **_replay_vision_spend_projection_rows(period_start, period_end),
        "teams_with_issues_created_total": [
            {"team_id": team_id, "total": total} for team_id, total in error_tracking_api.get_issue_counts_by_team()
        ],
        "teams_with_symbol_sets_count": [
            {"team_id": team_id, "total": total}
            for team_id, total in error_tracking_api.get_symbol_set_counts_by_team()
        ],
        "teams_with_resolved_symbol_sets_count": [
            {"team_id": team_id, "total": total}
            for team_id, total in error_tracking_api.get_symbol_set_counts_by_team(resolved_only=True)
        ],
        "teams_with_query_app_bytes_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_bytes",
            access_method="",
        ),
        "teams_with_query_app_rows_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_rows",
            access_method="",
        ),
        "teams_with_query_app_duration_ms": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="query_duration_ms",
            access_method="",
        ),
        "teams_with_query_api_bytes_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_bytes",
            access_method="personal_api_key",
        ),
        "teams_with_query_api_rows_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_rows",
            access_method="personal_api_key",
        ),
        "teams_with_query_api_duration_ms": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="query_duration_ms",
            access_method="personal_api_key",
        ),
        "teams_with_api_queries_count": api_queries_usage["count"],
        "teams_with_api_queries_read_bytes": api_queries_usage["read_bytes"],
        "teams_with_event_explorer_app_bytes_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_bytes",
            query_types=["EventsQuery"],
            access_method="",
        ),
        "teams_with_event_explorer_app_rows_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_rows",
            query_types=["EventsQuery"],
            access_method="",
        ),
        "teams_with_event_explorer_app_duration_ms": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="query_duration_ms",
            query_types=["EventsQuery"],
            access_method="",
        ),
        "teams_with_event_explorer_api_bytes_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_bytes",
            query_types=["EventsQuery"],
            access_method="personal_api_key",
        ),
        "teams_with_event_explorer_api_rows_read": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="read_rows",
            query_types=["EventsQuery"],
            access_method="personal_api_key",
        ),
        "teams_with_event_explorer_api_duration_ms": get_teams_with_query_metric(
            period_start,
            period_end,
            metric="query_duration_ms",
            query_types=["EventsQuery"],
            access_method="personal_api_key",
        ),
        "teams_with_active_external_data_schemas_in_period": get_teams_with_active_external_data_schemas_in_period(),
        "teams_with_active_batch_exports_in_period": get_teams_with_active_batch_exports_in_period(),
        "teams_with_dwh_tables_storage_in_s3_in_mib": get_teams_with_dwh_tables_storage_in_s3(),
        "teams_with_dwh_mat_views_storage_in_s3_in_mib": get_teams_with_dwh_mat_views_storage_in_s3(),
        "teams_with_dwh_total_storage_in_s3_in_mib": get_teams_with_dwh_total_storage_in_s3(),
        "teams_with_hog_function_calls_in_period": get_teams_with_hog_function_calls_in_period(
            period_start, period_end
        ),
        "teams_with_hog_function_fetch_calls_in_period": get_teams_with_hog_function_fetch_calls_in_period(
            period_start, period_end
        ),
        "teams_with_task_sandbox_seconds_in_period": task_sandbox_usage.seconds,
        "teams_with_task_sandbox_cpu_core_seconds_in_period": task_sandbox_usage.cpu_core_seconds,
        "teams_with_task_sandbox_memory_gib_seconds_in_period": task_sandbox_usage.memory_gib_seconds,
        "teams_with_workflow_transactional_emails_sent_in_period": get_teams_with_workflow_transactional_emails_sent_in_period(
            period_start, period_end
        ),
        "teams_with_active_hog_destinations_in_period": get_teams_with_active_hog_destinations_in_period(),
        "teams_with_active_hog_transformations_in_period": get_teams_with_active_hog_transformations_in_period(),
        "teams_with_logs_records_in_period": logs_records_rows,
        "teams_with_web_logs_records_in_period": sdk_logs_by_suffix["web"],
        "teams_with_ios_logs_records_in_period": sdk_logs_by_suffix["ios"],
        "teams_with_react_native_logs_records_in_period": sdk_logs_by_suffix["react_native"],
        "teams_with_android_logs_records_in_period": sdk_logs_by_suffix["android"],
        "teams_with_flutter_logs_records_in_period": sdk_logs_by_suffix["flutter"],
        "teams_with_ruby_logs_records_in_period": sdk_logs_by_suffix["ruby"],
        "teams_with_logs_distinct_patterns_in_period": get_teams_with_logs_distinct_patterns_in_period(
            period_start, period_end
        ),
        "teams_with_apm_tracing_bytes_in_period": apm_tracing_usage["bytes"],
        "teams_with_apm_tracing_spans_in_period": apm_tracing_usage["spans"],
        "teams_with_metrics_bytes_in_period": metrics_usage["bytes"],
        "teams_with_metrics_records_in_period": metrics_usage["records"],
        "teams_with_mcp_event_count_in_period": get_teams_with_mcp_event_count_in_period(period_start, period_end),
        **_business_knowledge_usage_rows(period_start, period_end),
    }


def _get_all_usage_data_as_team_rows(period_start: datetime, period_end: datetime) -> dict[str, Any]:
    """
    Gets all usage data for the specified period as a map of team_id -> value. This makes it faster
    to access the data than looping over all_data to find what we want.
    """
    all_data = _get_all_usage_data(period_start, period_end)
    # convert it to a map of team_id -> value
    for key, rows in all_data.items():
        all_data[key] = convert_team_usage_rows_to_dict(rows)
    return all_data


def iter_billable_teams(
    *,
    team_fields: Sequence[str],
    organization_fields: Sequence[str],
    organization_ids: Sequence[str] | None = None,
    buffer_teams: bool = False,
) -> Iterator[Team]:
    # Page organizations to avoid repeating their wide columns on every team or retaining them all.
    # Keyset pagination bounds the organization query even when PgBouncer disables server-side cursors.
    organizations = Organization.objects.exclude(for_internal_metrics=True).only(*organization_fields).order_by("id")
    if organization_ids:
        organizations = organizations.filter(id__in=organization_ids)

    # Each page is a separate read, so a project moved to a later organization during the scan
    # comes back in that organization's page. Yield each team once, or its usage is reported twice.
    yielded_team_ids: set[int] = set()
    page = organizations
    while batch := list(page[:BILLING_ORGANIZATION_BATCH_SIZE]):
        organizations_by_id = {organization.id: organization for organization in batch}
        # Streaming reports require all of an organization's teams to be contiguous.
        teams = (
            Team.objects.filter(organization_id__in=organizations_by_id)
            .exclude(is_demo=True)
            .only(*team_fields, "organization_id")
            .order_by("organization_id", "id")
        )
        # Callers that reconnect between writes must not leave a read cursor open across yields.
        team_iterator = iter(teams) if buffer_teams else teams.iterator(chunk_size=2_000)
        for team in team_iterator:
            if team.id in yielded_team_ids:
                continue
            yielded_team_ids.add(team.id)
            team.organization = organizations_by_id[team.organization_id]
            yield team
        if len(batch) < BILLING_ORGANIZATION_BATCH_SIZE:
            return
        page = organizations.filter(id__gt=batch[-1].id)


def _get_teams_for_usage_reports(*, organization_ids: Sequence[str] | None = None) -> Iterator[Team]:
    return iter_billable_teams(
        team_fields=("id", "name"),
        organization_fields=("id", "name", "created_at"),
        organization_ids=organization_ids,
    )


def _get_team_report(all_data: dict[str, Any], team: Team) -> UsageReportCounters:
    decide_requests_count_in_period = all_data["teams_with_decide_requests_count_in_period"].get(team.id, 0)
    local_evaluation_requests_count_in_period = all_data["teams_with_local_evaluation_requests_count_in_period"].get(
        team.id, 0
    )
    local_evaluation_not_modified_requests_count_in_period = all_data[
        "teams_with_local_evaluation_not_modified_requests_count_in_period"
    ].get(team.id, 0)
    ai_overage_bytes_in_period = all_data["teams_with_ai_overage_bytes_in_period"].get(team.id, 0)
    logs_bytes_in_period = all_data["teams_with_logs_bytes_in_period"].get(team.id, 0)
    apm_tracing_bytes_in_period = all_data["teams_with_apm_tracing_bytes_in_period"].get(team.id, 0)
    # Absent from counter reports and query results saved before the key existed.
    ai_compute_credits_used_in_period = all_data.get("teams_with_ai_compute_credits_used_in_period", {}).get(team.id, 0)
    return UsageReportCounters(
        event_count_in_period=all_data["teams_with_event_count_in_period"].get(team.id, 0),
        enhanced_persons_event_count_in_period=all_data["teams_with_enhanced_persons_event_count_in_period"].get(
            team.id, 0
        ),
        event_count_with_groups_in_period=all_data["teams_with_event_count_with_groups_in_period"].get(team.id, 0),
        event_count_from_langfuse_in_period=all_data["teams_with_event_count_from_langfuse_in_period"].get(team.id, 0),
        event_count_from_traceloop_in_period=all_data["teams_with_event_count_from_traceloop_in_period"].get(
            team.id, 0
        ),
        event_count_from_helicone_in_period=all_data["teams_with_event_count_from_helicone_in_period"].get(team.id, 0),
        event_count_from_keywords_ai_in_period=all_data["teams_with_event_count_from_keywords_ai_in_period"].get(
            team.id, 0
        ),
        recording_count_in_period=all_data["teams_with_recording_count_in_period"].get(team.id, 0),
        recording_bytes_in_period=all_data["teams_with_recording_bytes_in_period"].get(team.id, 0),
        zero_duration_recording_count_in_period=all_data["teams_with_zero_duration_recording_count_in_period"].get(
            team.id, 0
        ),
        mobile_recording_count_in_period=all_data["teams_with_mobile_recording_count_in_period"].get(team.id, 0),
        mobile_recording_bytes_in_period=all_data["teams_with_mobile_recording_bytes_in_period"].get(team.id, 0),
        mobile_billable_recording_count_in_period=all_data["teams_with_mobile_billable_recording_count_in_period"].get(
            team.id, 0
        ),
        heatmap_events_count_in_period=all_data["teams_with_heatmap_count_in_period"].get(team.id, 0),
        replay_vision_credits_used_in_period=all_data["teams_with_replay_vision_credits_used_in_period"].get(
            team.id, 0
        ),
        replay_vision_observation_count_in_period=all_data["teams_with_replay_vision_observation_count_in_period"].get(
            team.id, 0
        ),
        replay_vision_scanner_count=all_data["teams_with_replay_vision_scanner_count"].get(team.id, 0),
        replay_vision_scanner_active_count=all_data["teams_with_replay_vision_scanner_active_count"].get(team.id, 0),
        replay_vision_scanner_projected_credits=all_data["teams_with_replay_vision_scanner_projected_credits"].get(
            team.id, 0
        ),
        replay_vision_backfill_committed_credits=all_data["teams_with_replay_vision_backfill_committed_credits"].get(
            team.id, 0
        ),
        group_types_total=all_data["teams_with_group_types_total"].get(team.id, 0),
        decide_requests_count_in_period=decide_requests_count_in_period,
        local_evaluation_requests_count_in_period=local_evaluation_requests_count_in_period,
        local_evaluation_not_modified_requests_count_in_period=local_evaluation_not_modified_requests_count_in_period,
        billable_feature_flag_requests_count_in_period=billable_feature_flag_requests(
            decide=decide_requests_count_in_period,
            local_evaluation=local_evaluation_requests_count_in_period,
            local_evaluation_not_modified=local_evaluation_not_modified_requests_count_in_period,
        ),
        dashboard_count=all_data["teams_with_dashboard_count"].get(team.id, 0),
        dashboard_template_count=all_data["teams_with_dashboard_template_count"].get(team.id, 0),
        dashboard_shared_count=all_data["teams_with_dashboard_shared_count"].get(team.id, 0),
        dashboard_tagged_count=all_data["teams_with_dashboard_tagged_count"].get(team.id, 0),
        ff_count=all_data["teams_with_ff_count"].get(team.id, 0),
        ff_active_count=all_data["teams_with_ff_active_count"].get(team.id, 0),
        query_app_bytes_read=all_data["teams_with_query_app_bytes_read"].get(team.id, 0),
        query_app_rows_read=all_data["teams_with_query_app_rows_read"].get(team.id, 0),
        query_app_duration_ms=all_data["teams_with_query_app_duration_ms"].get(team.id, 0),
        query_api_bytes_read=all_data["teams_with_query_api_bytes_read"].get(team.id, 0),
        query_api_rows_read=all_data["teams_with_query_api_rows_read"].get(team.id, 0),
        query_api_duration_ms=all_data["teams_with_query_api_duration_ms"].get(team.id, 0),
        api_queries_query_count=all_data["teams_with_api_queries_count"].get(team.id, 0),
        api_queries_bytes_read=all_data["teams_with_api_queries_read_bytes"].get(team.id, 0),
        event_explorer_app_bytes_read=all_data["teams_with_event_explorer_app_bytes_read"].get(team.id, 0),
        event_explorer_app_rows_read=all_data["teams_with_event_explorer_app_rows_read"].get(team.id, 0),
        event_explorer_app_duration_ms=all_data["teams_with_event_explorer_app_duration_ms"].get(team.id, 0),
        event_explorer_api_bytes_read=all_data["teams_with_event_explorer_api_bytes_read"].get(team.id, 0),
        event_explorer_api_rows_read=all_data["teams_with_event_explorer_api_rows_read"].get(team.id, 0),
        event_explorer_api_duration_ms=all_data["teams_with_event_explorer_api_duration_ms"].get(team.id, 0),
        survey_count=all_data["teams_with_survey_count"].get(team.id, 0),
        survey_responses_count_in_period=all_data["teams_with_survey_responses_count_in_period"].get(team.id, 0),
        rows_synced_in_period=all_data["teams_with_rows_synced_in_period"].get(team.id, 0),
        free_historical_rows_synced_in_period=all_data["teams_with_free_historical_rows_synced_in_period"].get(
            team.id, 0
        ),
        rows_exported_in_period=all_data["teams_with_rows_exported_in_period"].get(team.id, 0),
        active_external_data_schemas_in_period=all_data["teams_with_active_external_data_schemas_in_period"].get(
            team.id, 0
        ),
        active_batch_exports_in_period=all_data["teams_with_active_batch_exports_in_period"].get(team.id, 0),
        dwh_total_storage_in_s3_in_mib=all_data["teams_with_dwh_total_storage_in_s3_in_mib"].get(team.id, 0),
        dwh_tables_storage_in_s3_in_mib=all_data["teams_with_dwh_tables_storage_in_s3_in_mib"].get(team.id, 0),
        dwh_mat_views_storage_in_s3_in_mib=all_data["teams_with_dwh_mat_views_storage_in_s3_in_mib"].get(team.id, 0),
        issues_created_total=all_data["teams_with_issues_created_total"].get(team.id, 0),
        symbol_sets_count=all_data["teams_with_symbol_sets_count"].get(team.id, 0),
        resolved_symbol_sets_count=all_data["teams_with_resolved_symbol_sets_count"].get(team.id, 0),
        exceptions_captured_in_period=all_data["teams_with_exceptions_captured_in_period"].get(team.id, 0),
        web_exceptions_captured_in_period=all_data["teams_with_web_exceptions_captured_in_period"].get(team.id, 0),
        js_lite_exceptions_captured_in_period=all_data["teams_with_js_lite_exceptions_captured_in_period"].get(
            team.id, 0
        ),
        node_exceptions_captured_in_period=all_data["teams_with_node_exceptions_captured_in_period"].get(team.id, 0),
        go_exceptions_captured_in_period=all_data["teams_with_go_exceptions_captured_in_period"].get(team.id, 0),
        java_exceptions_captured_in_period=all_data["teams_with_java_exceptions_captured_in_period"].get(team.id, 0),
        ruby_exceptions_captured_in_period=all_data["teams_with_ruby_exceptions_captured_in_period"].get(team.id, 0),
        python_exceptions_captured_in_period=all_data["teams_with_python_exceptions_captured_in_period"].get(
            team.id, 0
        ),
        android_exceptions_captured_in_period=all_data["teams_with_android_exceptions_captured_in_period"].get(
            team.id, 0
        ),
        react_native_exceptions_captured_in_period=all_data[
            "teams_with_react_native_exceptions_captured_in_period"
        ].get(team.id, 0),
        ios_exceptions_captured_in_period=all_data["teams_with_ios_exceptions_captured_in_period"].get(team.id, 0),
        flutter_exceptions_captured_in_period=all_data["teams_with_flutter_exceptions_captured_in_period"].get(
            team.id, 0
        ),
        unknown_exceptions_captured_in_period=all_data["teams_with_unknown_exceptions_captured_in_period"].get(
            team.id, 0
        ),
        hog_function_calls_in_period=all_data["teams_with_hog_function_calls_in_period"].get(team.id, 0),
        hog_function_fetch_calls_in_period=all_data["teams_with_hog_function_fetch_calls_in_period"].get(team.id, 0),
        cdp_billable_invocations_in_period=all_data["teams_with_cdp_billable_invocations_in_period"].get(team.id, 0),
        web_events_count_in_period=all_data["teams_with_web_events_count_in_period"].get(team.id, 0),
        web_lite_events_count_in_period=all_data["teams_with_web_lite_events_count_in_period"].get(team.id, 0),
        node_events_count_in_period=all_data["teams_with_node_events_count_in_period"].get(team.id, 0),
        node_mcp_events_count_in_period=all_data["teams_with_node_mcp_events_count_in_period"].get(team.id, 0),
        python_mcp_events_count_in_period=all_data["teams_with_python_mcp_events_count_in_period"].get(team.id, 0),
        rust_mcp_events_count_in_period=all_data["teams_with_rust_mcp_events_count_in_period"].get(team.id, 0),
        go_mcp_events_count_in_period=all_data["teams_with_go_mcp_events_count_in_period"].get(team.id, 0),
        ruby_mcp_events_count_in_period=all_data["teams_with_ruby_mcp_events_count_in_period"].get(team.id, 0),
        web_mcp_events_count_in_period=all_data["teams_with_web_mcp_events_count_in_period"].get(team.id, 0),
        mcp_tool_call_events_count_in_period=all_data["teams_with_mcp_tool_call_events_count_in_period"].get(
            team.id, 0
        ),
        mcp_missing_capability_events_count_in_period=all_data[
            "teams_with_mcp_missing_capability_events_count_in_period"
        ].get(team.id, 0),
        mcp_initialize_events_count_in_period=all_data["teams_with_mcp_initialize_events_count_in_period"].get(
            team.id, 0
        ),
        mcp_tools_list_events_count_in_period=all_data["teams_with_mcp_tools_list_events_count_in_period"].get(
            team.id, 0
        ),
        mcp_resource_read_events_count_in_period=all_data["teams_with_mcp_resource_read_events_count_in_period"].get(
            team.id, 0
        ),
        mcp_resources_list_events_count_in_period=all_data["teams_with_mcp_resources_list_events_count_in_period"].get(
            team.id, 0
        ),
        mcp_prompt_get_events_count_in_period=all_data["teams_with_mcp_prompt_get_events_count_in_period"].get(
            team.id, 0
        ),
        mcp_prompts_list_events_count_in_period=all_data["teams_with_mcp_prompts_list_events_count_in_period"].get(
            team.id, 0
        ),
        **{
            f"{metric}_count_in_period": all_data[f"teams_with_{metric}_count_in_period"].get(team.id, 0)
            for metric in MCP_TOOL_CALL_QUALITY_METRICS
        },
        openclaw_events_count_in_period=all_data["teams_with_openclaw_events_count_in_period"].get(team.id, 0),
        opencode_events_count_in_period=all_data["teams_with_opencode_events_count_in_period"].get(team.id, 0),
        posthog_pi_events_count_in_period=all_data["teams_with_posthog_pi_events_count_in_period"].get(team.id, 0),
        posthog_ai_events_count_in_period=all_data["teams_with_posthog_ai_events_count_in_period"].get(team.id, 0),
        posthog_python_ai_events_count_in_period=all_data["teams_with_posthog_python_ai_events_count_in_period"].get(
            team.id, 0
        ),
        posthog_dotnet_ai_events_count_in_period=all_data["teams_with_posthog_dotnet_ai_events_count_in_period"].get(
            team.id, 0
        ),
        edge_events_count_in_period=all_data["teams_with_edge_events_count_in_period"].get(team.id, 0),
        convex_events_count_in_period=all_data["teams_with_convex_events_count_in_period"].get(team.id, 0),
        android_events_count_in_period=all_data["teams_with_android_events_count_in_period"].get(team.id, 0),
        kmp_events_count_in_period=all_data["teams_with_kmp_events_count_in_period"].get(team.id, 0),
        flutter_events_count_in_period=all_data["teams_with_flutter_events_count_in_period"].get(team.id, 0),
        ios_events_count_in_period=all_data["teams_with_ios_events_count_in_period"].get(team.id, 0),
        go_events_count_in_period=all_data["teams_with_go_events_count_in_period"].get(team.id, 0),
        java_events_count_in_period=all_data["teams_with_java_events_count_in_period"].get(team.id, 0),
        react_native_events_count_in_period=all_data["teams_with_react_native_events_count_in_period"].get(team.id, 0),
        ruby_events_count_in_period=all_data["teams_with_ruby_events_count_in_period"].get(team.id, 0),
        python_events_count_in_period=all_data["teams_with_python_events_count_in_period"].get(team.id, 0),
        php_events_count_in_period=all_data["teams_with_php_events_count_in_period"].get(team.id, 0),
        laravel_events_count_in_period=all_data["teams_with_laravel_events_count_in_period"].get(team.id, 0),
        dotnet_events_count_in_period=all_data["teams_with_dotnet_events_count_in_period"].get(team.id, 0),
        elixir_events_count_in_period=all_data["teams_with_elixir_events_count_in_period"].get(team.id, 0),
        unity_events_count_in_period=all_data["teams_with_unity_events_count_in_period"].get(team.id, 0),
        godot_events_count_in_period=all_data["teams_with_godot_events_count_in_period"].get(team.id, 0),
        unreal_events_count_in_period=all_data["teams_with_unreal_events_count_in_period"].get(team.id, 0),
        roblox_events_count_in_period=all_data["teams_with_roblox_events_count_in_period"].get(team.id, 0),
        rust_events_count_in_period=all_data["teams_with_rust_events_count_in_period"].get(team.id, 0),
        rust_ffi_events_count_in_period=all_data["teams_with_rust_ffi_events_count_in_period"].get(team.id, 0),
        electron_events_count_in_period=all_data["teams_with_electron_events_count_in_period"].get(team.id, 0),
        ai_event_count_in_period=all_data["teams_with_ai_event_count_in_period"].get(team.id, 0),
        ai_ingested_event_count_in_period=all_data["teams_with_ai_event_count_in_period"].get(team.id, 0),
        ai_overage_bytes_in_period=ai_overage_bytes_in_period,
        ai_overage_mb_in_period=int(ai_overage_bytes_in_period // 1_000_000),
        mcp_event_count_in_period=all_data["teams_with_mcp_event_count_in_period"].get(team.id, 0),
        business_knowledge_chunks_in_period=all_data["teams_with_business_knowledge_chunks_in_period"].get(team.id, 0),
        business_knowledge_queries_in_period=all_data["teams_with_business_knowledge_queries_in_period"].get(
            team.id, 0
        ),
        ai_credits_used_in_period=combine_ai_credits(
            all_data["teams_with_ai_credits_used_in_period"].get(team.id, 0), ai_compute_credits_used_in_period
        ),
        ai_compute_credits_used_in_period=ai_compute_credits_used_in_period,
        signals_credits_used_in_period=all_data["teams_with_signals_credits_used_in_period"].get(team.id, 0),
        signals_spend_credits_used_in_period=all_data["teams_with_signals_spend_credits_used_in_period"].get(
            team.id, 0
        ),
        posthog_code_credits_used_in_period=combine_posthog_code_credits(
            all_data["teams_with_posthog_code_credits_used_in_period"].get(team.id, 0),
            all_data["teams_with_sandbox_compute_credits_used_in_period"].get(team.id, 0),
        ),
        posthog_code_token_credits_used_in_period=all_data["teams_with_posthog_code_credits_used_in_period"].get(
            team.id, 0
        ),
        sandbox_compute_credits_used_in_period=all_data["teams_with_sandbox_compute_credits_used_in_period"].get(
            team.id, 0
        ),
        sandbox_compute_cpu_millicore_seconds_in_period=all_data[
            "teams_with_sandbox_compute_cpu_millicore_seconds_in_period"
        ].get(team.id, 0),
        sandbox_compute_memory_mib_seconds_in_period=all_data[
            "teams_with_sandbox_compute_memory_mib_seconds_in_period"
        ].get(team.id, 0),
        task_sandbox_seconds_in_period=all_data["teams_with_task_sandbox_seconds_in_period"].get(team.id, 0),
        task_sandbox_cpu_core_seconds_in_period=all_data["teams_with_task_sandbox_cpu_core_seconds_in_period"].get(
            team.id, 0
        ),
        task_sandbox_memory_gib_seconds_in_period=all_data["teams_with_task_sandbox_memory_gib_seconds_in_period"].get(
            team.id, 0
        ),
        active_hog_destinations_in_period=all_data["teams_with_active_hog_destinations_in_period"].get(team.id, 0),
        active_hog_transformations_in_period=all_data["teams_with_active_hog_transformations_in_period"].get(
            team.id, 0
        ),
        workflow_emails_sent_in_period=all_data["teams_with_workflow_emails_sent_in_period"].get(team.id, 0),
        workflow_transactional_emails_sent_in_period=all_data[
            "teams_with_workflow_transactional_emails_sent_in_period"
        ].get(team.id, 0),
        workflow_push_sent_in_period=all_data["teams_with_workflow_push_sent_in_period"].get(team.id, 0),
        workflow_sms_sent_in_period=all_data["teams_with_workflow_sms_sent_in_period"].get(team.id, 0),
        workflow_billable_invocations_in_period=all_data["teams_with_workflow_billable_invocations_in_period"].get(
            team.id, 0
        ),
        logs_and_traces_mb_in_period=int((logs_bytes_in_period + apm_tracing_bytes_in_period) // 1_000_000),
        logs_bytes_in_period=logs_bytes_in_period,
        logs_records_in_period=all_data["teams_with_logs_records_in_period"].get(team.id, 0),
        logs_mb_in_period=int(logs_bytes_in_period // 1_000_000),
        logs_retention_14d_mb_in_period=int(
            all_data["teams_with_logs_retention_14d_bytes_in_period"].get(team.id, 0) // 1_000_000
        ),
        logs_retention_30d_mb_in_period=int(
            all_data["teams_with_logs_retention_30d_bytes_in_period"].get(team.id, 0) // 1_000_000
        ),
        logs_retention_90d_mb_in_period=int(
            all_data["teams_with_logs_retention_90d_bytes_in_period"].get(team.id, 0) // 1_000_000
        ),
        logs_retention_mb_days_in_period=int(
            all_data["teams_with_logs_retention_byte_days_in_period"].get(team.id, 0) // 1_000_000
        ),
        web_logs_records_in_period=all_data["teams_with_web_logs_records_in_period"].get(team.id, 0),
        ios_logs_records_in_period=all_data["teams_with_ios_logs_records_in_period"].get(team.id, 0),
        react_native_logs_records_in_period=all_data["teams_with_react_native_logs_records_in_period"].get(team.id, 0),
        android_logs_records_in_period=all_data["teams_with_android_logs_records_in_period"].get(team.id, 0),
        flutter_logs_records_in_period=all_data["teams_with_flutter_logs_records_in_period"].get(team.id, 0),
        ruby_logs_records_in_period=all_data["teams_with_ruby_logs_records_in_period"].get(team.id, 0),
        logs_distinct_patterns_in_period=all_data["teams_with_logs_distinct_patterns_in_period"].get(team.id, 0),
        apm_tracing_bytes_in_period=apm_tracing_bytes_in_period,
        apm_tracing_spans_in_period=all_data["teams_with_apm_tracing_spans_in_period"].get(team.id, 0),
        apm_tracing_mb_in_period=int(apm_tracing_bytes_in_period // 1_000_000),
        metrics_records_in_period=all_data["teams_with_metrics_records_in_period"].get(team.id, 0),
        metrics_mb_in_period=int(all_data["teams_with_metrics_bytes_in_period"].get(team.id, 0) // 1_000_000),
    )


def _add_team_report_to_org_reports(
    org_reports: dict[str, OrgReport],
    team: Team,
    team_report: UsageReportCounters,
    period_start: datetime,
) -> None:
    org_id = str(team.organization.id)
    if org_id not in org_reports:
        org_report = OrgReport(
            date=period_start.strftime("%Y-%m-%d"),
            organization_id=org_id,
            organization_name=team.organization.name,
            organization_created_at=team.organization.created_at.isoformat(),
            organization_user_count=get_org_user_count(org_id),
            team_count=1,
            teams={str(team.id): team_report},
            **dataclasses.asdict(team_report),  # Clone the team report as the basis
        )
        org_reports[org_id] = org_report
    else:
        org_report = org_reports[org_id]
        org_report.teams[str(team.id)] = team_report
        org_report.team_count += 1

        # Iterate on all fields of the UsageReportCounters and add the values from the team report to the org report
        for field in dataclasses.fields(UsageReportCounters):
            if hasattr(team_report, field.name):
                setattr(
                    org_report,
                    field.name,
                    getattr(org_report, field.name) + getattr(team_report, field.name),
                )


def iter_reports_with_offline_evaluation_usage(
    reports: Iterable[OrgReport],
    offline_usage: dict[str, dict[int, int]],
    period_start: datetime,
    *,
    organization_ids: Sequence[str] | None = None,
) -> Iterator[OrgReport]:
    def add_usage(report: OrgReport) -> OrgReport:
        for team_id, quantity in offline_usage.get(report.organization_id, {}).items():
            team_key = str(team_id)
            if team_key not in report.teams:
                report.teams[team_key] = UsageReportCounters(
                    **{field.name: 0 for field in dataclasses.fields(UsageReportCounters)}
                )
            team_report = report.teams[team_key]
            team_report.ai_offline_eval_metric_count_in_period = quantity
            team_report.ai_event_count_in_period = team_report.ai_ingested_event_count_in_period + quantity
        report.ai_offline_eval_metric_count_in_period = sum(offline_usage.get(report.organization_id, {}).values())
        report.ai_event_count_in_period = (
            report.ai_ingested_event_count_in_period + report.ai_offline_eval_metric_count_in_period
        )
        return report

    seen: set[str] = set()
    for report in reports:
        seen.add(report.organization_id)
        yield add_usage(report)
    missing = offline_usage.keys() - seen
    if organization_ids:
        missing &= set(organization_ids)
    user_counts = dict(
        OrganizationMembership.objects.filter(organization_id__in=missing)
        .values("organization_id")
        .annotate(count=Count("id"))
        .values_list("organization_id", "count")
    )
    for organization in Organization.objects.filter(id__in=missing).only("id", "name", "created_at").iterator():
        yield add_usage(
            OrgReport(
                date=period_start.strftime("%Y-%m-%d"),
                organization_id=str(organization.id),
                organization_name=organization.name,
                organization_created_at=organization.created_at.isoformat(),
                organization_user_count=user_counts.get(organization.id, 0),
                team_count=0,
                teams={},
                **dataclasses.asdict(
                    UsageReportCounters(**{field.name: 0 for field in dataclasses.fields(UsageReportCounters)})
                ),
            )
        )


def _ai_prepaid_credits_enabled(organization_id: str) -> bool:
    # Fails closed. Billing gates the same keys on the same flag. The flag stays off before an organization's
    # start day, while the old AI counters still bill every call.
    try:
        enabled = posthoganalytics.feature_enabled(
            AI_PREPAID_CREDITS_FLAG,
            organization_id,
            groups={"organization": organization_id},
            group_properties={"organization": {"id": organization_id}},
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("ai_prepaid_credits_flag_check_failed", organization_id=organization_id, exc_info=True)
        return False
    return enabled is True


def _ai_gateway_usage_by_org(rows: Iterable[BillingUsageRow]) -> dict[str, dict[str, int]]:
    by_org: dict[str, dict[str, int]] = {}
    skipped: Counter[str] = Counter()
    for row in rows:
        if row.product not in AI_GATEWAY_BILLING_PRODUCTS:
            skipped[row.product] += 1
            continue
        usage = by_org.setdefault(row.org_id, dict.fromkeys(AI_GATEWAY_USAGE_KEYS, 0))
        usage[_ai_gateway_usage_key(row.product, "credit_paid")] += row.credit_paid_micros
        usage[_ai_gateway_usage_key(row.product, "overage")] += row.overage_micros
        usage[_ai_gateway_usage_key(row.product, "free")] += row.free_micros
    if skipped:
        logger.warning("ai_gateway_usage_unknown_products_skipped", rows_by_product=dict(skipped))
    return by_org


def _read_ai_gateway_usage(period: DayRange, organization_ids: Sequence[str] | None) -> dict[str, dict[str, int]]:
    day = period.start.date().isoformat()
    day_end = period.start + timedelta(days=1)
    try:
        usage = get_billing_usage(interval="day", start=period.start, end=day_end, org_ids=organization_ids or ())
        if usage.final_through < day_end:
            logger.warning(
                "ai_gateway_usage_skipped",
                day=day,
                reason=f"the day is not final: final_through is {usage.final_through.isoformat()}",
            )
            return {}
        return _ai_gateway_usage_by_org(usage.rows)
    except Exception as err:
        logger.warning("ai_gateway_usage_skipped", day=day, reason=str(err))
        # A deployment without the gateway and a gateway without the route are normal states, so they send no
        # error event.
        if not isinstance(err, AIGatewayNotConfigured | AIGatewayRouteNotFound):
            capture_exception(err)
        return {}


def add_ai_gateway_usage(
    org_reports: dict[str, OrgReport], period: DayRange, *, organization_ids: Sequence[str] | None = None
) -> None:
    """Set the AI gateway's usage keys for the day on the reports of organizations with the ai-prepaid-credits flag.

    The keys stay off every report when the read fails or the gateway's day is not final. The rest of each report
    does not change.
    """
    without_report = 0
    for organization_id, usage in _read_ai_gateway_usage(period, organization_ids).items():
        report = org_reports.get(organization_id)
        if report is None:
            without_report += 1
            continue
        # Check the flag only for organizations with gateway rows, not for every organization in the run.
        if not _ai_prepaid_credits_enabled(organization_id):
            continue
        for key, micros in usage.items():
            setattr(report, key, micros)
    if without_report:
        logger.warning("ai_gateway_usage_organizations_without_report", count=without_report)


def _get_all_org_reports(*, period: DayRange) -> dict[str, OrgReport]:
    logger.info("Querying all org reports", period_start=period.start, period_end=period.end)

    offline_usage = get_offline_evaluation_usage(period.start, period.start + timedelta(days=1))
    all_data = _get_all_usage_data_as_team_rows(period.start, period.end)

    org_reports: dict[str, OrgReport] = {}
    teams_count = 0

    logger.info("Generating org reports")

    for team in _get_teams_for_usage_reports():
        teams_count += 1
        team_report = _get_team_report(all_data, team)
        _add_team_report_to_org_reports(org_reports, team, team_report, period.start)

    logger.info("Generating org reports complete", teams_count=teams_count, org_reports_count=len(org_reports))

    return {
        report.organization_id: report
        for report in iter_reports_with_offline_evaluation_usage(org_reports.values(), offline_usage, period.start)
    }


def _get_full_org_usage_report(org_report: OrgReport, instance_metadata: InstanceMetadata) -> FullUsageReport:
    return FullUsageReport(
        **dataclasses.asdict(org_report),
        **dataclasses.asdict(instance_metadata),
    )


def _get_full_org_usage_report_as_dict(full_report: FullUsageReport) -> dict[str, Any]:
    report = {
        **dataclasses.asdict(full_report),
        "has_non_zero_usage": has_non_zero_usage(full_report),
    }
    for field in ("usage_sources", "counter_comparisons", *AI_GATEWAY_USAGE_KEYS):
        if report[field] is None:
            del report[field]
    return report


def _usage_counter_diagnostic_batches(
    missing: dict[str, dict[str, UsageCounterComparison]],
) -> Iterator[dict[str, dict[str, UsageCounterComparison]]]:
    # Leave room for the SDK envelope and properties below its 900 KiB event limit.
    max_bytes = 500_000
    batch: dict[str, dict[str, UsageCounterComparison]] = {}
    size = 2
    for org_id, comparisons in missing.items():
        entry_size = len(json.dumps({org_id: comparisons}).encode("utf-8"))
        if entry_size > max_bytes:
            raise ValueError("A usage counter diagnostic entry exceeds the event size limit")
        if batch and size + entry_size > max_bytes:
            yield batch
            batch = {}
            size = 2
        batch[org_id] = comparisons
        size += entry_size
    if batch:
        yield batch


def iter_reports_with_usage_counter_metadata(
    org_reports: Iterable[OrgReport],
    counter_report: UsageCounterReport,
    *,
    caller: UsageCounterCaller,
    date: str,
    organization_ids: list[str] | None = None,
) -> Iterator[OrgReport]:
    if not counter_report.usage_sources:
        yield from org_reports
        return
    report_orgs: set[str] = set()
    report_teams: set[int] = set()
    missing: dict[str, dict[str, UsageCounterComparison]] = {}
    wanted = set(organization_ids) if organization_ids else None
    comparison_team_owners: dict[int, str] | None = None
    for report in org_reports:
        report.usage_sources = counter_report.usage_sources
        report.counter_comparisons = {} if counter_report.counter_comparisons is not None else None
        if counter_report.counter_comparisons is not None:
            org_id = report.organization_id
            if report.ai_offline_eval_metric_count_in_period and comparison_team_owners is None:
                comparison_team_owners = {
                    team_id: str(owner)
                    for team_id, owner in Team.objects.filter(
                        is_demo=False, organization__for_internal_metrics=False
                    ).values_list("id", "organization_id")
                }
            teams = [
                int(team_id)
                for team_id in report.teams
                if comparison_team_owners is None or comparison_team_owners.get(int(team_id)) == org_id
            ]
            report_orgs.add(org_id)
            report_teams.update(teams)
            reported = has_non_zero_usage(report)
            for field, rows in counter_report.counter_comparisons.items():
                comparison: UsageCounterComparison = {
                    "legacy": sum(rows.legacy_by_team.get(team_id, 0) for team_id in teams),
                    "realtime": sum(sum(rows.realtime_by_team.get(team_id, {}).values()) for team_id in teams),
                }
                assert report.counter_comparisons is not None
                report.counter_comparisons[field] = comparison
                if (
                    (comparison["legacy"] or comparison["realtime"])
                    and not reported
                    and (wanted is None or org_id in wanted)
                ):
                    missing.setdefault(org_id, {})[field] = comparison
        yield report
    if counter_report.counter_comparisons is None:
        return
    for field, rows in counter_report.counter_comparisons.items():
        # A team in no report keeps the organization on its records, so deleted organizations still show as missing.
        unreported: dict[str, int] = {}
        for team_id, orgs in rows.realtime_by_team.items():
            if team_id in report_teams:
                continue
            for org_id, quantity in orgs.items():
                if org_id not in report_orgs and (wanted is None or org_id in wanted):
                    unreported[org_id] = unreported.get(org_id, 0) + quantity
        for org_id, quantity in unreported.items():
            if quantity:
                missing.setdefault(org_id, {})[field] = {"legacy": 0, "realtime": quantity}
    try:
        SHADOW_MISSING_ORGS.labels(caller=caller).set(len(missing))
        if missing:
            logger.warning("usage_counter_shadow_missing_organizations", caller=caller, date=date, count=len(missing))
            with ph_scoped_capture(region=get_instance_region() or "US") as capture:
                for batch in _usage_counter_diagnostic_batches(missing):
                    capture(
                        distinct_id="internal_billing_events",
                        event="usage counter shadow missing organizations",
                        properties={"caller": caller, "date": date, "organizations": batch},
                    )
    except Exception:
        logger.exception("usage_counter_shadow_diagnostics_failed", caller=caller, date=date)


def build_org_reports(all_data: dict[str, Any], period_start: datetime) -> dict[str, OrgReport]:
    """Aggregate per-team `all_data` rows into per-organization `OrgReport`s.

    Public facade that bundles `_get_teams_for_usage_reports`, `_get_team_report`,
    and `_add_team_report_to_org_reports` so callers (e.g. the Temporal
    workflow) don't need to import the private helpers individually.
    """
    org_reports: dict[str, OrgReport] = {}
    for team in _get_teams_for_usage_reports():
        team_report = _get_team_report(all_data, team)
        _add_team_report_to_org_reports(org_reports, team, team_report, period_start)
    return org_reports


def serialize_full_org_report(org_report: OrgReport, instance_metadata: InstanceMetadata) -> dict[str, Any]:
    """Combine an `OrgReport` with `InstanceMetadata` and serialize to a dict.

    Public facade equivalent to `_get_full_org_usage_report` followed by
    `_get_full_org_usage_report_as_dict`. The result includes the
    `has_non_zero_usage` flag and is the shape billing consumes.
    """
    full = _get_full_org_usage_report(org_report, instance_metadata)
    return _get_full_org_usage_report_as_dict(full)


def _queue_report(producer: Any, organization_id: str, full_report_dict: dict[str, Any]) -> None:
    json_data = json.dumps(
        {"organization_id": organization_id, "usage_report": full_report_dict},
        separators=(",", ":"),
    )
    compressed_bytes = gzip.compress(json_data.encode("utf-8"))
    compressed_b64 = base64.b64encode(compressed_bytes).decode("ascii")

    message_attributes = {
        "content_encoding": "gzip",
        "content_type": "application/json",
    }

    response = producer.send_message(message_body=compressed_b64, message_attributes=message_attributes)

    if not response:
        logger.exception(f"Failed to send usage report for organization {organization_id}")

    return


@shared_task(**USAGE_REPORT_PARENT_TASK_KWARGS, max_retries=3)
def send_all_org_usage_reports(
    dry_run: bool = False,
    at: Optional[str] = None,
    skip_capture_event: bool = False,
    organization_ids: Optional[list[str]] = None,
) -> None:
    are_usage_reports_disabled = posthoganalytics.feature_enabled("disable-usage-reports", "internal_billing_events")
    if are_usage_reports_disabled:
        posthoganalytics.capture_exception(Exception(f"Usage reports are disabled for {at}"))
        return

    at_date = parser.parse(at) if at else None
    period = get_previous_day(at=at_date)

    instance_metadata = get_instance_metadata(period)

    producer = None
    try:
        if settings.EE_AVAILABLE:
            from ee.sqs.SQSProducer import get_sqs_producer

            producer = get_sqs_producer("usage_reports")
    except Exception:
        pass

    pha_client = get_ph_client(sync_mode=True, max_retries=SYNC_SEND_MAX_RETRIES, timeout=SYNC_SEND_TIMEOUT_SECONDS)

    if organization_ids:
        logger.info(
            "Sending usage reports for specific organizations",
            org_count=len(organization_ids),
            organization_ids=organization_ids,
        )

    logger.info("Querying usage report data")
    query_time_start = datetime.now()

    org_reports = _get_all_org_reports(period=period)

    if organization_ids:
        original_count = len(org_reports)
        org_reports = {org_id: report for org_id, report in org_reports.items() if org_id in organization_ids}
        filtered_count = len(org_reports)
        missing_orgs = set(organization_ids) - set(org_reports.keys())
        logger.info(
            f"Filtered org reports from {original_count} to {filtered_count} organizations",
            requested_org_count=len(organization_ids),
            found_org_count=filtered_count,
            missing_orgs=missing_orgs or None,
        )

    add_ai_gateway_usage(org_reports, period, organization_ids=organization_ids)

    filtering_properties: dict[str, Any] = {"filtered": organization_ids is not None}
    if organization_ids:
        filtering_properties["requested_org_count"] = len(organization_ids)
        filtering_properties["requested_missing_org_count"] = len(missing_orgs) if missing_orgs else None

    query_time_duration = (datetime.now() - query_time_start).total_seconds()
    logger.info(f"Found {len(org_reports)} org reports. It took {query_time_duration} seconds.")

    total_orgs = len(org_reports)
    total_orgs_sent = 0
    capture_tasks_queued = 0
    pace_capture_tasks = True
    queue_wait_seconds = 0.0

    logger.info("Sending usage reports to billing")
    queue_time_start = datetime.now()

    pha_client.capture(
        distinct_id="internal_billing_events",
        event="usage reports starting",
        properties={
            "total_orgs": total_orgs,
            "region": get_instance_region(),
            **filtering_properties,
        },
        groups={"instance": settings.SITE_URL},
    )

    for org_report in org_reports.values():
        try:
            organization_id = org_report.organization_id

            full_report = _get_full_org_usage_report(org_report, instance_metadata)
            full_report_dict = _get_full_org_usage_report_as_dict(full_report)

            if dry_run:
                logger.info(f"Dry run, skipping sending for organization {organization_id}")
                continue

            # First capture the events to PostHog
            if not skip_capture_event:
                try:
                    if pace_capture_tasks and capture_tasks_queued % USAGE_REPORT_QUEUE_CHECK_INTERVAL == 0:
                        wait_start = time.monotonic()
                        pace_capture_tasks = _wait_for_usage_reports_queue(
                            max_wait_seconds=min(
                                USAGE_REPORT_QUEUE_MAX_WAIT_SECONDS,
                                USAGE_REPORT_QUEUE_MAX_TOTAL_WAIT_SECONDS - queue_wait_seconds,
                            )
                        )
                        queue_wait_seconds += time.monotonic() - wait_start

                    at_date_str = at_date.isoformat() if at_date else None
                    capture_report.delay(
                        organization_id=organization_id,
                        full_report_dict=full_report_dict,
                        at_date=at_date_str,
                    )
                    capture_tasks_queued += 1
                except Exception as capture_err:
                    logger.exception(
                        f"Failed to capture report for organization {organization_id}",
                        error=capture_err,
                    )

            # Then send the reports to billing through SQS (only if the producer is available)
            if has_non_zero_usage(full_report) and producer:
                try:
                    _queue_report(producer, organization_id, full_report_dict)
                    total_orgs_sent += 1
                except Exception as err:
                    logger.exception(
                        f"Failed to queue report for organization {organization_id}",
                        error=err,
                    )

        except Exception as loop_err:
            logger.exception(f"Failed to process organization {organization_id}", error=loop_err)

    queue_time_duration = (datetime.now() - queue_time_start).total_seconds()
    pha_client.capture(
        distinct_id="internal_billing_events",
        event="usage reports complete",
        properties={
            "total_orgs": total_orgs,
            "period_start": period.start.isoformat(),
            "period_end": period.end.isoformat(),
            "total_orgs_sent": total_orgs_sent,
            "query_time": query_time_duration,
            "queue_time": queue_time_duration,
            "queue_wait_time": queue_wait_seconds,
            "total_time": query_time_duration + queue_time_duration,
            "region": get_instance_region(),
            **filtering_properties,
        },
        groups={"instance": settings.SITE_URL},
    )

    logger.info(f"Usage reports complete. Total orgs: {total_orgs}, total orgs sent: {total_orgs_sent}.")
