from dataclasses import field
from datetime import date
from enum import Enum
from typing import Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen


class PaginationType(Enum):
    # Entity list endpoints (users, workspaces, api_keys, ...) page with after_id/before_id cursors
    # and signal continuation via has_more + last_id.
    CURSOR = "cursor"
    # The usage_report/cost_report endpoints page with an opaque `page` token echoed back as
    # `next_page`, alongside has_more.
    PAGE = "page"
    # The RBAC group and role endpoints are entity lists, but page with the same opaque
    # `page`/`next_page` token the reports use instead of an `after_id` cursor.
    PAGE_TOKEN = "page_token"
    # A single object, not a list: `/organizations/me`.
    SINGLE = "single"


class AnalyticsWindowKind(Enum):
    # `/organizations/analytics/users` and the connector/plugin/skill breakdowns answer for one `date`.
    DATE = "date"
    # The per-user cost and token usage reports answer for a `starting_at`/`ending_at` range.
    RANGE = "range"
    # `/organizations/analytics/summaries` answers for a `starting_date`/`ending_date` calendar-date
    # range, returning one entry per day in it.
    DATE_RANGE = "date_range"


class AccessFamily(Enum):
    """Credential a group of endpoints needs beyond the Claude Console Admin API key.

    `get_endpoint_permissions` probes one endpoint per family and reports the result against every
    table in that family, so the customer deselects the tables their key cannot reach instead of
    watching them fail to sync.
    """

    # Claude Enterprise Analytics API: a claude.ai Analytics key carrying `read:analytics`.
    ANALYTICS = "analytics"
    # Claude Enterprise group reads: an Admin API key created in claude.ai for every linked
    # organization, carrying `read:rbac_groups`. Groups are owned by the enterprise as a whole, which
    # is why the key has to cover all linked organizations.
    RBAC_GROUPS = "rbac_groups"
    # Claude Enterprise custom-role reads: an Admin API key created in claude.ai carrying
    # `read:members`. Anthropic exposes no separate role scope.
    RBAC_ROLES = "rbac_roles"
    # Claude Enterprise spend limit reads: an Admin API key created in claude.ai carrying
    # `read:spend_limits`. A Claude Console organization answers 400 for these routes.
    SPEND_LIMITS = "spend_limits"
    # The dimensional cost and token usage reports: a Claude Console Admin API key or a key carrying
    # `read:analytics`. A key that reaches the per-seat analytics tables may still be denied here, and
    # the reverse, so the family gets its own probe.
    ANALYTICS_USAGE_COST = "analytics_usage_cost"
    # Claude Enterprise Plugins API: an Admin API key created in claude.ai carrying `read:plugins` or
    # `read:org_audit`. A Claude Console organization does not serve these routes.
    PLUGINS = "plugins"


def _datetime_incremental_field(name: str) -> IncrementalField:
    return {
        "label": name,
        "type": IncrementalFieldType.DateTime,
        "field": name,
        "field_type": IncrementalFieldType.DateTime,
    }


@frozen
class FanOutConfig:
    """Single-hop fan-out over a parent endpoint in this same catalog.

    Anthropic serves no org-wide list for these sub-resources, so the source enumerates the parent
    endpoint and requests the sub-resource once per parent row.
    """

    # Catalog name of the parent endpoint.
    parent: str
    # Placeholder in the child `path` that the parent's id fills.
    path_param: str
    # Column the parent's id is stamped onto. The member rows already carry their parent id, but the
    # role permission rows carry none of their own, so without the stamp their key is unpopulated.
    id_column: str


@frozen
class AnthropicEndpointConfig:
    name: str
    path: str
    pagination: PaginationType
    primary_keys: list[str]
    # Stable creation-style timestamp used for datetime partitioning. Never an `updated_at`-style
    # field (Anthropic entities don't expose one anyway).
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # `supports_incremental` is only ever True where the API exposes a genuine server-side time
    # filter (the report endpoints via `starting_at`). Entity lists have no updated-since filter, so
    # they are full-refresh only.
    supports_incremental: bool = False
    # Report buckets get restated as late usage lands, so append would materialize duplicate rows;
    # they are merge-only. Entity lists are full refresh (no append either).
    supports_append: bool = False
    # Report-only: bucket granularity and the dimensions we group each bucket by.
    bucket_width: Optional[str] = None
    group_by: list[str] = field(default_factory=list)
    limit: Optional[int] = None
    # Re-read window (seconds) applied to the incremental watermark by the pipeline before it reaches
    # the source, so each run re-pulls recently-restated buckets. Merge dedupes them on the primary key.
    default_incremental_lookback_seconds: Optional[int] = None
    # Set where the endpoint has no org-wide list and has to be reached one parent at a time.
    fan_out: Optional[FanOutConfig] = None
    # Claude Code analytics takes a single `starting_at` day per request, so it fans out one windowed
    # request per calendar day from the watermark (or launch floor) to today.
    fan_out_over_days: bool = False
    # Extra static query params merged into every request (e.g. include_archived on workspaces).
    extra_params: dict[str, str] = field(default_factory=dict)
    # The Claude Enterprise Analytics endpoints answer for one date (or one date range) per request,
    # so the source fans out one request per UTC day. Set to the window shape the endpoint takes.
    analytics_window: Optional[AnalyticsWindowKind] = None
    # Days by which the newest requestable day trails today. The engagement endpoints answer 400 for
    # a day their export has not covered yet, so their fan-out has to stop short of today.
    analytics_lag_days: int = 0
    # Oldest `starting_at` the endpoint accepts, in days before today. None means no such limit.
    analytics_max_history_days: Optional[int] = None
    # Response key the rows sit under. Every endpoint uses `data` except the summaries endpoint.
    data_selector: str = "data"
    # Set where the endpoint needs a credential the Claude Console Admin API key is not.
    access_family: Optional[AccessFamily] = None
    # `anthropic-beta` header value a beta endpoint requires on every request.
    beta: Optional[str] = None
    # Query param that carries `bucket_width` on a RANGE analytics endpoint.
    bucket_width_param: str = "bucket_width"
    should_sync_default: bool = True


# The usage report rejects a query whose `group_by` fans out further than it will serve, answering
# 400 for the whole request rather than a truncated page — and the ceiling is not documented, so it
# can't be picked up front. These are the group_by sets to try in order, richest first: the source
# drops to the next one when the API rejects the request, so a sync lands on the finest breakdown
# that org's report will actually serve instead of failing. Unused dimensions come back null and the
# row's synthesized `id` stays unique across whichever combination was accepted.
USAGE_GROUP_BY_FALLBACKS: list[list[str]] = [
    [
        "account_id",
        "api_key_id",
        "service_account_id",
        "workspace_id",
        "model",
        "service_tier",
        "context_window",
        "inference_geo",
    ],
    # Without the per-actor dimensions, which multiply out fastest.
    ["workspace_id", "model", "service_tier", "context_window", "inference_geo"],
    # The breakdown the cost report already serves at this bucket width.
    ["workspace_id", "model"],
    # Bucket totals only — the narrowest query the endpoint can be asked for.
    [],
]
_USAGE_GROUP_BY = USAGE_GROUP_BY_FALLBACKS[0]
_COST_GROUP_BY = ["workspace_id", "description"]

# Time buckets per cost report page, at the documented `1d` maximum. The report endpoints are the
# rate-limited part of this source — Anthropic supports polling them about once a minute for
# sustained use — and every page is one request, so walking history at the API's default of 7
# buckets spends more than four times the request budget for the same rows.
COST_REPORT_PAGE_BUCKETS = 31
# The usage report multiplies each bucket out by `group_by`, and a page whose results overflow the
# report's per-response cap is rejected with a 400. Its page stays at the API default of 7 buckets.
USAGE_REPORT_PAGE_BUCKETS = 7
# A run with no watermark walks all history from DEFAULT_STARTING_AT, and for most organizations
# the early pages are empty. An empty page cannot overflow, so that walk starts at the `1d` maximum,
# which cuts its request count about four times. The walk drops to USAGE_REPORT_PAGE_BUCKETS at the
# first page that the API rejects, and returns to this size when it narrows the group_by.
USAGE_REPORT_HISTORY_PAGE_BUCKETS = 31

# One day of restated buckets is re-pulled on every incremental run. Anthropic notes usage/cost data
# lands a few minutes after requests complete and a day's bucket keeps accumulating until it closes,
# so a trailing day covers late arrivals; merge dedupes the overlap on the synthesized `id`.
_REPORT_LOOKBACK_SECONDS = 60 * 60 * 24

# The Claude Enterprise Analytics API serves no data before this date, and answers 400 for an
# earlier one, so the day fan-out starts here on a full refresh.
ANALYTICS_DATA_FLOOR = date(2026, 1, 1)
# Rows per analytics page, at the documented maximum. Each page is one request against an
# organization-wide 60-requests-per-minute limit, so ask for as many rows per request as allowed.
ANALYTICS_PAGE_SIZE = 1000
# Engagement data for a day lands about a day later, and the most recent available day is often two
# days back. Requesting a day the export has not covered yet fails the whole request with a 400 that
# names the latest available day, so the engagement fan-out stops two days short of today.
ANALYTICS_ENGAGEMENT_LAG_DAYS = 2
# The per-user cost and usage reports reject a `starting_at` more than 365 days old. Stop a day
# inside that bound so a long-running full refresh cannot age past it mid-sync.
ANALYTICS_REPORT_MAX_HISTORY_DAYS = 364
# Engagement metrics for a day may be revised by a few percent over the following days, so re-pull a
# trailing window on every incremental run; merge dedupes the overlap on the synthesized `id`.
_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS = 60 * 60 * 24 * 3
# Per-user cost and usage are refreshed about every four hours and stay open to revision for around
# 30 days as late events arrive and reconciliation runs. A week of re-pulled days keeps the recent
# tail accurate at a bounded request cost; run a full refresh for invoicing-grade totals.
_ANALYTICS_REPORT_LOOKBACK_SECONDS = 60 * 60 * 24 * 7

# Path prefixes for the Claude Enterprise user management reads. A denial from one of these means
# the key lacks that family's scope, or the organization is not on Claude Enterprise at all, so the
# source maps them to their own messages in `get_non_retryable_errors`.
RBAC_GROUPS_PATH = "/v1/organizations/rbac_groups"
RBAC_ROLES_PATH = "/v1/organizations/rbac_roles"
SPEND_LIMITS_PATH = "/v1/organizations/spend_limits"
ANALYTICS_COST_PATH = "/v1/organizations/analytics/cost"
ANALYTICS_USAGE_PATH = "/v1/organizations/analytics/usage"
# Not under SPEND_LIMITS_PATH, so its denials need their own entries in `get_non_retryable_errors`.
SPEND_LIMIT_INCREASE_REQUESTS_PATH = "/v1/organizations/spend_limit_increase_requests"
# Shared prefix of the plugin and plugin marketplace lists.
PLUGINS_PATH_PREFIX = "/v1/organizations/plugin"
PLUGINS_PATH = "/v1/organizations/plugins"
PLUGIN_MARKETPLACES_PATH = "/v1/organizations/plugin_marketplaces"

SPEND_LIMIT_READS_BETA = "spend-limit-reads-2026-09-26"
ANALYTICS_USAGE_COST_BETA = "analytics-usage-cost-2026-08-24"
# Without it the plugin routes answer 404, exactly as if they did not exist.
PLUGINS_BETA = "ce-plugins-2026-09-01"
# The plugin list caps `limit` at 100, below the 1000 the other entity lists allow.
PLUGINS_PAGE_SIZE = 100

# Dimensions the cost and token usage reports break each day out by, at the report's limit of five.
# `actor_type` stands in for `actor`: the report returns a separate row for each identity it cannot
# render, all with a null actor, so a per-identity grain would have no unique key. The per-seat
# reports above already carry the per-user breakdown.
_ANALYTICS_DIMENSIONS = ["actor_type", "api_key_id", "workspace_id", "model", "product"]
# The cost report also splits each row by cost component and token type. These two do not count
# toward the five-dimension limit.
_ANALYTICS_COST_DIMENSIONS = [*_ANALYTICS_DIMENSIONS, "cost_type", "token_type"]

ANTHROPIC_ENDPOINTS: dict[str, AnthropicEndpointConfig] = {
    # The organization the key belongs to, as one row. It carries no timestamp, so the table is not
    # partitioned.
    "organization": AnthropicEndpointConfig(
        name="organization",
        path="/v1/organizations/me",
        pagination=PaginationType.SINGLE,
        primary_keys=["id"],
        data_selector="$",
    ),
    "users": AnthropicEndpointConfig(
        name="users",
        path="/v1/organizations/users",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="added_at",
    ),
    "invites": AnthropicEndpointConfig(
        name="invites",
        path="/v1/organizations/invites",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="invited_at",
    ),
    "workspaces": AnthropicEndpointConfig(
        name="workspaces",
        path="/v1/organizations/workspaces",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
        # Include archived workspaces so the dimension table stays complete (archived workspaces are
        # still referenced by historical usage/cost rows).
        extra_params={"include_archived": "true"},
    ),
    "api_keys": AnthropicEndpointConfig(
        name="api_keys",
        path="/v1/organizations/api_keys",
        pagination=PaginationType.CURSOR,
        primary_keys=["id"],
        partition_key="created_at",
    ),
    # No org-wide member list exists; fan out over every workspace's /members endpoint. The key must
    # carry the workspace id since one user can be a member of many workspaces.
    "workspace_members": AnthropicEndpointConfig(
        name="workspace_members",
        path="/v1/organizations/workspaces/{workspace_id}/members",
        pagination=PaginationType.CURSOR,
        primary_keys=["workspace_id", "user_id"],
        fan_out=FanOutConfig(parent="workspaces", path_param="workspace_id", id_column="workspace_id"),
    ),
    # Claude Enterprise user management: the groups a member can hold, the membership join onto the
    # users above, and the custom roles a group's `roles` field points at. These need an Admin API
    # key created in claude.ai for a Claude Enterprise organization, which a Claude Console Admin API
    # key is not, so they stay off by default and `get_endpoint_permissions` reports whether the
    # configured key can reach them.
    "rbac_groups": AnthropicEndpointConfig(
        name="rbac_groups",
        path=RBAC_GROUPS_PATH,
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        partition_key="created_at",
        access_family=AccessFamily.RBAC_GROUPS,
        should_sync_default=False,
    ),
    "rbac_group_members": AnthropicEndpointConfig(
        name="rbac_group_members",
        path=f"{RBAC_GROUPS_PATH}/{{group_id}}/members",
        pagination=PaginationType.PAGE_TOKEN,
        # One user can hold many groups, so the key carries the group id.
        primary_keys=["group_id", "user_id"],
        partition_key="created_at",
        fan_out=FanOutConfig(parent="rbac_groups", path_param="group_id", id_column="group_id"),
        access_family=AccessFamily.RBAC_GROUPS,
        should_sync_default=False,
    ),
    "rbac_roles": AnthropicEndpointConfig(
        name="rbac_roles",
        path=RBAC_ROLES_PATH,
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        partition_key="created_at",
        access_family=AccessFamily.RBAC_ROLES,
        should_sync_default=False,
    ),
    # A permission row carries neither an id nor a timestamp, so `id` is synthesized from the role
    # plus the action and resource the row grants (see anthropic.py) and the table is not partitioned.
    "rbac_role_permissions": AnthropicEndpointConfig(
        name="rbac_role_permissions",
        path=f"{RBAC_ROLES_PATH}/{{role_id}}/permissions",
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        fan_out=FanOutConfig(parent="rbac_roles", path_param="role_id", id_column="role_id"),
        access_family=AccessFamily.RBAC_ROLES,
        should_sync_default=False,
    ),
    # No service_accounts endpoint: Anthropic serves service accounts only to an org:admin OAuth
    # token and rejects the Admin API key this source authenticates with, so the table can never
    # sync. `service_account_id` still resolves as a usage_report group_by dimension below.
    "usage_report": AnthropicEndpointConfig(
        name="usage_report",
        path="/v1/organizations/usage_report/messages",
        pagination=PaginationType.PAGE,
        # `id` is synthesized from the bucket start + every group_by dimension (see anthropic.py):
        # a non-null, stable key so merge updates a bucket in place as its metrics get restated.
        primary_keys=["id"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        bucket_width="1d",
        group_by=_USAGE_GROUP_BY,
        limit=USAGE_REPORT_PAGE_BUCKETS,
        default_incremental_lookback_seconds=_REPORT_LOOKBACK_SECONDS,
    ),
    "cost_report": AnthropicEndpointConfig(
        name="cost_report",
        path="/v1/organizations/cost_report",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        bucket_width="1d",  # cost report only supports daily granularity
        group_by=_COST_GROUP_BY,
        limit=COST_REPORT_PAGE_BUCKETS,
        default_incremental_lookback_seconds=_REPORT_LOOKBACK_SECONDS,
    ),
    # Claude Code analytics: one record per user per day. The endpoint windows on a single `starting_at`
    # day (page-cursored within the day), so the source fans out day by day. Split into two tables — the
    # per-day productivity metrics here, the per-model token/cost breakdown below — because those two
    # sit at different grains.
    "claude_code_analytics": AnthropicEndpointConfig(
        name="claude_code_analytics",
        path="/v1/organizations/usage_report/claude_code",
        pagination=PaginationType.PAGE,
        # `id` is synthesized from the day and every actor/terminal dimension (see anthropic.py).
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        fan_out_over_days=True,
        limit=1000,
        # The current day keeps accruing (up to a 1-hour delay), so re-pull the trailing day; merge
        # dedupes the overlap on the synthesized `id`.
        default_incremental_lookback_seconds=_REPORT_LOOKBACK_SECONDS,
    ),
    "claude_code_model_breakdown": AnthropicEndpointConfig(
        name="claude_code_model_breakdown",
        path="/v1/organizations/usage_report/claude_code",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        fan_out_over_days=True,
        limit=1000,
        default_incremental_lookback_seconds=_REPORT_LOOKBACK_SECONDS,
    ),
    # Claude Enterprise Analytics API: per-seat engagement, and cost and token usage attributed to a
    # seat user. These need a Claude Enterprise key carrying the `read:analytics` scope, which a
    # Claude Console Admin API key is not, so they stay off by default and `get_endpoint_permissions`
    # reports whether the configured key can reach them.
    "analytics_user_activity": AnthropicEndpointConfig(
        name="analytics_user_activity",
        path="/v1/organizations/analytics/users",
        pagination=PaginationType.PAGE,
        # `id` is synthesized from the requested day and the user id (see anthropic.py). The response
        # carries no day of its own, so the source stamps the day it asked for onto every row.
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        analytics_window=AnalyticsWindowKind.DATE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    "analytics_user_cost": AnthropicEndpointConfig(
        name="analytics_user_cost",
        path="/v1/organizations/analytics/user_cost_report",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        analytics_window=AnalyticsWindowKind.RANGE,
        analytics_max_history_days=ANALYTICS_REPORT_MAX_HISTORY_DAYS,
        # A row only carries its own `starting_at` when a bucket width is set. Without one the whole
        # requested range collapses into a single undated row per user, whose grain would then depend
        # on how wide a window the sync happened to ask for.
        bucket_width="1d",
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_REPORT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    "analytics_user_usage": AnthropicEndpointConfig(
        name="analytics_user_usage",
        path="/v1/organizations/analytics/user_usage_report",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        analytics_window=AnalyticsWindowKind.RANGE,
        analytics_max_history_days=ANALYTICS_REPORT_MAX_HISTORY_DAYS,
        bucket_width="1d",
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_REPORT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    # Adoption breakdowns from the same Claude Enterprise Analytics export as the per-seat tables
    # above: one row per (day, connector), (day, plugin) and (day, skill). Each answers for one
    # `date` and page-cursors within it, so they take the same day-by-day fan-out as the per-seat
    # activity table. No `group_by` is requested, so the row grain is the entity alone.
    "analytics_connector_usage": AnthropicEndpointConfig(
        name="analytics_connector_usage",
        path="/v1/organizations/analytics/connectors",
        pagination=PaginationType.PAGE,
        # `id` is synthesized from the requested day and the entity name (see anthropic.py). The
        # response carries no day of its own, so the source stamps the day it asked for onto every row.
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        analytics_window=AnalyticsWindowKind.DATE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    "analytics_plugin_usage": AnthropicEndpointConfig(
        name="analytics_plugin_usage",
        path="/v1/organizations/analytics/plugins",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        analytics_window=AnalyticsWindowKind.DATE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    "analytics_skill_usage": AnthropicEndpointConfig(
        name="analytics_skill_usage",
        path="/v1/organizations/analytics/skills",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        analytics_window=AnalyticsWindowKind.DATE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    # Per-project chat activity (one row per (day, project)) and the artifact-creation cube (one row
    # per (day, artifact type, shared flag)). Both answer for one `date`, like the breakdowns above.
    # No `group_by` is requested, so the artifact cube comes back whole in one response.
    "analytics_chat_project_usage": AnthropicEndpointConfig(
        name="analytics_chat_project_usage",
        path="/v1/organizations/analytics/apps/chat/projects",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        analytics_window=AnalyticsWindowKind.DATE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    "analytics_artifact_activity": AnthropicEndpointConfig(
        name="analytics_artifact_activity",
        path="/v1/organizations/analytics/artifacts",
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="date",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("date")],
        analytics_window=AnalyticsWindowKind.DATE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    # Org-wide rolled-up activity as Anthropic reports it: active users over the day plus the 7- and
    # 30-day rolling windows, assigned seats, and the adoption rates derived from them. One row per
    # UTC day, each carrying its own `starting_at`, so the day is the grain and the key.
    "analytics_summaries": AnthropicEndpointConfig(
        name="analytics_summaries",
        path="/v1/organizations/analytics/summaries",
        pagination=PaginationType.PAGE,
        primary_keys=["starting_at"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        analytics_window=AnalyticsWindowKind.DATE_RANGE,
        analytics_lag_days=ANALYTICS_ENGAGEMENT_LAG_DAYS,
        # The endpoint answers a whole range in one response and takes no pagination parameters, so
        # it gets no `limit` and its rows sit under `summaries` rather than `data`.
        data_selector="summaries",
        default_incremental_lookback_seconds=_ANALYTICS_ENGAGEMENT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS,
        should_sync_default=False,
    ),
    # Spend limits: the limits configured at each scope, and the limit each member resolves to with
    # their spend so far. Both need an Admin API key created in claude.ai for a Claude Enterprise
    # organization, so they stay off by default and `get_endpoint_permissions` reports whether the
    # configured key can reach them. Neither endpoint filters by time, so both are full refresh.
    "spend_limits": AnthropicEndpointConfig(
        name="spend_limits",
        path=SPEND_LIMITS_PATH,
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        partition_key="created_at",
        access_family=AccessFamily.SPEND_LIMITS,
        beta=SPEND_LIMIT_READS_BETA,
        should_sync_default=False,
    ),
    # One row per (member, period). A row carries no id or timestamp of its own, so `id` is
    # synthesized from the member and the period (see anthropic.py) and the table is not partitioned.
    "spend_limits_effective": AnthropicEndpointConfig(
        name="spend_limits_effective",
        path=f"{SPEND_LIMITS_PATH}/effective",
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        access_family=AccessFamily.SPEND_LIMITS,
        should_sync_default=False,
    ),
    # Members' requests for a higher spend limit. A request moves from pending to approved or denied,
    # and the list filters by status and requester only, so the table is full refresh. A pending
    # request carries the requester's live spend summary.
    "spend_limit_increase_requests": AnthropicEndpointConfig(
        name="spend_limit_increase_requests",
        path=SPEND_LIMIT_INCREASE_REQUESTS_PATH,
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        partition_key="created_at",
        access_family=AccessFamily.SPEND_LIMITS,
        should_sync_default=False,
    ),
    # Cost and token usage broken out by dimension, one request per UTC day like the per-seat reports.
    # These are beta endpoints that draw on the organization's report rate limit, so they stay off by
    # default.
    "analytics_cost": AnthropicEndpointConfig(
        name="analytics_cost",
        path=ANALYTICS_COST_PATH,
        pagination=PaginationType.PAGE,
        # `id` is synthesized from the day and every requested dimension (see anthropic.py).
        primary_keys=["id"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        analytics_window=AnalyticsWindowKind.RANGE,
        analytics_max_history_days=ANALYTICS_REPORT_MAX_HISTORY_DAYS,
        bucket_width="1d",
        bucket_width_param="time_bucket_width",
        group_by=_ANALYTICS_COST_DIMENSIONS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_REPORT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS_USAGE_COST,
        beta=ANALYTICS_USAGE_COST_BETA,
        should_sync_default=False,
    ),
    "analytics_usage": AnthropicEndpointConfig(
        name="analytics_usage",
        path=ANALYTICS_USAGE_PATH,
        pagination=PaginationType.PAGE,
        primary_keys=["id"],
        partition_key="starting_at",
        supports_incremental=True,
        incremental_fields=[_datetime_incremental_field("starting_at")],
        analytics_window=AnalyticsWindowKind.RANGE,
        analytics_max_history_days=ANALYTICS_REPORT_MAX_HISTORY_DAYS,
        bucket_width="1d",
        bucket_width_param="time_bucket_width",
        group_by=_ANALYTICS_DIMENSIONS,
        limit=ANALYTICS_PAGE_SIZE,
        default_incremental_lookback_seconds=_ANALYTICS_REPORT_LOOKBACK_SECONDS,
        access_family=AccessFamily.ANALYTICS_USAGE_COST,
        beta=ANALYTICS_USAGE_COST_BETA,
        should_sync_default=False,
    ),
    # One row per rate-limit group (a model family, or an API surface such as batches or web search)
    # with its limiter values. The entry id is stable within the organization. No timestamp, so the
    # table is not partitioned.
    "rate_limits": AnthropicEndpointConfig(
        name="rate_limits",
        path="/v1/organizations/rate_limits",
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
    ),
    # Claude Enterprise plugin inventory and the marketplaces it lives in. A plugin's served version
    # changes in place, and the `created_at` filter would miss those changes, so both are full refresh.
    "plugins": AnthropicEndpointConfig(
        name="plugins",
        path=PLUGINS_PATH,
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        partition_key="created_at",
        limit=PLUGINS_PAGE_SIZE,
        access_family=AccessFamily.PLUGINS,
        beta=PLUGINS_BETA,
        should_sync_default=False,
    ),
    "plugin_marketplaces": AnthropicEndpointConfig(
        name="plugin_marketplaces",
        path=PLUGIN_MARKETPLACES_PATH,
        pagination=PaginationType.PAGE_TOKEN,
        primary_keys=["id"],
        partition_key="created_at",
        access_family=AccessFamily.PLUGINS,
        beta=PLUGINS_BETA,
        should_sync_default=False,
    ),
}

ENDPOINTS = tuple(ANTHROPIC_ENDPOINTS.keys())

# Raised when a schema row names an endpoint the catalog no longer has, and matched by
# `get_non_retryable_errors` so the sync retires the row rather than retrying.
ENDPOINT_RETIRED_ERROR = "Table no longer available from Anthropic"

# Path prefix shared by every Claude Enterprise Analytics endpoint. A 403 from one of these means the
# key lacks the `read:analytics` scope rather than organization admin access, so the source maps it to
# its own message in `get_non_retryable_errors`.
ANALYTICS_PATH_PREFIX = "/v1/organizations/analytics/"

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in ANTHROPIC_ENDPOINTS.items()
}
