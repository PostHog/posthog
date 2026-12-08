import copy
import json
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta
from enum import Enum
from functools import lru_cache, partial
from itertools import batched, groupby
from time import time
from typing import Any, Optional, TypedDict, cast

from django.conf import settings
from django.db import DatabaseError, InterfaceError, close_old_connections, transaction
from django.db.models import TextField
from django.db.models.expressions import RawSQL
from django.db.models.functions import MD5, Cast
from django.utils import timezone

import structlog
import dateutil.parser
import posthoganalytics
from redis.client import Pipeline

from posthog.cache_utils import cache_for
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.constants import AvailableFeature
from posthog.dataclasses import frozen
from posthog.event_usage import report_organization_action
from posthog.exceptions_capture import capture_exception
from posthog.models.organization import Organization, OrganizationUsageInfo
from posthog.models.team.team import Team
from posthog.quota_migration import (
    QuotaReconciliationSnapshots,
    SecondaryQuotaStoreUnavailable,
    quota_reads_use_secondary,
    quota_shadow_read_sampled,
    read_secondary_quota_store,
    reconcile_secondary_quota_sets,
    run_secondary_quota_operation,
    shadow_read_secondary_quota_store,
    snapshot_quota_stores,
)
from posthog.quota_redis import (
    ROWS_SYNCED_LIMIT_KEY,
    ROWS_SYNCED_WRITE_BATCH_SIZE,
    QuotaRedisClient,
    add_rows_synced_quota_batch,
    execute_quota_read_pipeline,
    remove_quota_tokens,
)
from posthog.redis import get_client
from posthog.tasks.usage_report import (
    combine_ai_credits,
    combine_posthog_code_credits,
    convert_team_usage_rows_to_dict,
    get_self_driving_credits_used_in_period_for_org,
    get_self_driving_credits_used_in_period_for_orgs,
    get_signals_credited_refund_credits_for_org,
    get_teams_with_api_queries_metrics,
    get_teams_with_apm_tracing_usage_in_period,
    get_teams_with_mcp_event_count_in_period,
    iter_billable_teams,
)
from posthog.usage_counters import UsageCounter, UsageCounterMode, UsageCounterPlan, UsageCounterService
from posthog.utils import DayRange, get_current_day, get_previous_day

from products.ai_observability.backend.offline_evaluation_billing import get_offline_evaluation_usage
from products.feature_flags.backend.flag_analytics import billable_feature_flag_requests

from ee.billing.quota_usage import QuotaUsageBatch, retry_quota_database_operation

logger = structlog.get_logger(__name__)

QUOTA_ORGANIZATION_BATCH_SIZE = 1_000

QUOTA_LIMIT_DATA_RETENTION_FLAG = "retain-data-past-quota-limit"

QUOTA_LIMIT_MEDIUM_TRUST_GRACE_PERIOD_DAYS = 1
QUOTA_LIMIT_MEDIUM_HIGH_TRUST_GRACE_PERIOD_DAYS = 3
QUOTA_LIMIT_HIGH_TRUST_GRACE_PERIOD_DAYS = 5

# Feature flags always get a 2-day grace period regardless of trust score
FEATURE_FLAGS_GRACE_PERIOD_DAYS = 2
# Far in the future because only reactivation lifts the limit, and not every deployment has a quota run to renew it.
DEACTIVATED_ORG_FLAGS_LIMIT_DAYS = 3650

# Lookup table for trust scores to grace period days
GRACE_PERIOD_DAYS: dict[int, int] = {
    3: 0,
    7: QUOTA_LIMIT_MEDIUM_TRUST_GRACE_PERIOD_DAYS,
    10: QUOTA_LIMIT_MEDIUM_HIGH_TRUST_GRACE_PERIOD_DAYS,
    15: QUOTA_LIMIT_HIGH_TRUST_GRACE_PERIOD_DAYS,
}


class OrgQuotaLimitingInformation(TypedDict):
    quota_limited_until: Optional[int]
    quota_limiting_suspended_until: Optional[int]


# These quota resource identifiers match billing default_plans_config.yml usage_key.
# These keys should match OrganizationUsageInfo and UsageCounters.
class QuotaResource(Enum):
    EVENTS = "events"
    EXCEPTIONS = "exceptions"
    RECORDINGS = "recordings"
    ROWS_SYNCED = "rows_synced"
    FEATURE_FLAG_REQUESTS = "feature_flag_requests"
    API_QUERIES = "api_queries_read_bytes"
    SURVEY_RESPONSES = "survey_responses"
    LLM_EVENTS = "llm_events"
    MCP_EVENTS = "mcp_events"
    CDP_TRIGGER_EVENTS = "cdp_trigger_events"
    ROWS_EXPORTED = "rows_exported"
    AI_CREDITS = "ai_credits"
    SIGNALS_CREDITS = "signals_credits"
    SIGNALS_SPEND_CREDITS = "signals_spend_credits"
    POSTHOG_CODE_CREDITS = "posthog_code_credits"
    WORKFLOW_EMAILS = "workflow_emails"
    WORKFLOW_PUSH = "workflow_push"
    WORKFLOW_DESTINATIONS = "workflow_destinations_dispatched"
    # Covers logs and traces together: they are one product with one free tier and one price.
    LOGS_MB_INGESTED = "logs_mb_ingested"
    REPLAY_VISION_CREDITS = "replay_vision_credits"


class QuotaLimitingCaches(Enum):
    QUOTA_LIMITER_CACHE_KEY = "@posthog/quota-limits/"
    QUOTA_LIMITING_SUSPENDED_KEY = "@posthog/quota-limiting-suspended/"


def self_driving_quota_resource(organization: Organization) -> QuotaResource:
    summary = (organization.usage or {}).get("signals_spend_credits") or {}
    cutoff = summary.get("billing_start_date")
    if cutoff is not None and date.fromisoformat(cutoff) <= timezone.now().date():
        return QuotaResource.SIGNALS_SPEND_CREDITS
    return QuotaResource.SIGNALS_CREDITS


OVERAGE_BUFFER = {
    QuotaResource.EVENTS: 0,
    QuotaResource.EXCEPTIONS: 0,
    QuotaResource.RECORDINGS: 1000,
    QuotaResource.ROWS_SYNCED: 0,
    QuotaResource.FEATURE_FLAG_REQUESTS: 0,
    QuotaResource.API_QUERIES: 0,
    QuotaResource.SURVEY_RESPONSES: 0,
    QuotaResource.LLM_EVENTS: 0,
    QuotaResource.MCP_EVENTS: 0,
    QuotaResource.CDP_TRIGGER_EVENTS: 0,
    QuotaResource.ROWS_EXPORTED: 0,
    QuotaResource.AI_CREDITS: 0,
    QuotaResource.SIGNALS_CREDITS: 0,
    QuotaResource.SIGNALS_SPEND_CREDITS: 0,
    QuotaResource.POSTHOG_CODE_CREDITS: 0,
    QuotaResource.WORKFLOW_EMAILS: 0,
    QuotaResource.WORKFLOW_PUSH: 0,
    QuotaResource.WORKFLOW_DESTINATIONS: 0,
    QuotaResource.LOGS_MB_INGESTED: 0,
    QuotaResource.REPLAY_VISION_CREDITS: 0,
}

# These resources are exempt from any grace periods, whether trust-based or never_drop_data
GRACE_PERIOD_EXEMPT_RESOURCES: set[QuotaResource] = {
    QuotaResource.AI_CREDITS,
    QuotaResource.SIGNALS_CREDITS,
    QuotaResource.SIGNALS_SPEND_CREDITS,
    QuotaResource.REPLAY_VISION_CREDITS,
    QuotaResource.POSTHOG_CODE_CREDITS,
}


# These should be kept in sync with OrganizationUsageInfo.
class UsageCounters(TypedDict):
    events: int
    exceptions: int
    recordings: int
    rows_synced: int
    feature_flag_requests: int
    api_queries_read_bytes: int
    survey_responses: int
    llm_events: int
    mcp_events: int
    cdp_trigger_events: int
    rows_exported: int
    ai_credits: int
    signals_credits: int
    signals_spend_credits: int
    posthog_code_credits: int
    posthog_code_token_credits: int
    sandbox_compute_credits: int
    sandbox_compute_cpu_millicore_seconds: int
    sandbox_compute_memory_mib_seconds: int
    workflow_emails: int
    workflow_push: int
    workflow_destinations_dispatched: int
    logs_mb_ingested: int
    replay_vision_credits: int


INFORMATIONAL_USAGE_RESOURCES = (
    "posthog_code_token_credits",
    "sandbox_compute_credits",
    "sandbox_compute_cpu_millicore_seconds",
    "sandbox_compute_memory_mib_seconds",
)
BILLING_STATUS_STAMP_KEYS = ("billing_status_computed_at", "billing_latest_usage_report_date")
# PostHog's counts for one quota resource, keyed by UTC date. Only the quota run and the signals refresh write it.
DAILY_USAGE_FIELD = "daily_usage"
# The quota run that writes yesterday's finished counts into `daily_usage` sets this key for that day.
YESTERDAY_FINISHED_KEY_PREFIX = "@posthog/quota-limits-yesterday-finished/"
YESTERDAY_FINISHED_TTL = timedelta(days=2)
# -------------------------------------------------------------------------------------------------
# REDIS FUNCTIONS
# -------------------------------------------------------------------------------------------------

# In redis, we store the tokens in a sorted set with the timestamp as the score.
# E.g. key: @posthog/quota-limits/recordings, value: {"phc_PWDYpjHUGMyJOmLhQXB4il4So2lWh1BMjgdXi9FIXYK": 1737867600}
# E.g. key: @posthog/quota-limiting-suspended/recordings, value: {"phc_PWDYpjHUGMyJOmLhQXB4il4So2lWh1BMjgdXi9FIXYK": 1737867600}

# Redis rejects a command with more than this many arguments, counting the command name and the key.
REDIS_MAX_COMMAND_ARGUMENTS = 1024 * 1024


def _queue_zadd(pipe: Pipeline, key: str, tokens: Mapping[str, int]) -> None:
    for token_batch in batched(tokens.items(), (REDIS_MAX_COMMAND_ARGUMENTS - 2) // 2, strict=False):
        pipe.zadd(key, dict(token_batch))


def replace_limited_team_tokens(
    resource: QuotaResource, tokens: Mapping[str, int], cache_key: QuotaLimitingCaches
) -> None:
    """
    Replaces the all tokens in the cache with the new ones.
    """
    key = f"{cache_key.value}{resource.value}"
    pipe = get_client().pipeline()
    pipe.delete(key)
    _queue_zadd(pipe, key, tokens)
    pipe.execute()


def reconcile_limited_team_tokens(
    resource: QuotaResource,
    snapshot_tokens: Iterable[str],
    tokens: Mapping[str, int],
    cache_key: QuotaLimitingCaches,
    *,
    store_snapshots: QuotaReconciliationSnapshots | None = None,
) -> None:
    """
    Writes one quota run's verdict into the cache without discarding entries the run never saw.

    `snapshot_tokens` is what the run read at its start. A snapshot token the run no longer lists
    is removed. A listed token is added or has its score refreshed. A token in neither set was
    added after the snapshot, by `refresh_org_self_driving_quota` when a PR landed or by
    `update_org_billing_quotas` on a billing sync, while this run was in flight. The run judged
    that org from state that predates the write, so its verdict is stale for that org and the
    entry is kept; the next run reads the persisted `quota_limited_until` marker and settles it.
    A wholesale replace would drop that entry and unblock the org until the next run.
    Expired scores are purged so entries that lapsed on their own do not accumulate.
    """
    key = f"{cache_key.value}{resource.value}"
    now = timezone.now().timestamp()
    shared_tokens = store_snapshots.shared[key] if store_snapshots is not None else snapshot_tokens
    stale_tokens = [token for token in shared_tokens if token not in tokens]
    pipe = get_client().pipeline()
    pipe.zremrangebyscore(key, "-inf", now)
    for stale_batch in batched(stale_tokens, REDIS_MAX_COMMAND_ARGUMENTS - 2, strict=False):
        pipe.zrem(key, *stale_batch)
    cutoff = store_snapshots.shared_rows_synced_cutoff if store_snapshots and key == ROWS_SYNCED_LIMIT_KEY else None
    if cutoff is None:
        _queue_zadd(pipe, key, tokens)
    else:
        for token_batch in batched(tokens.items(), ROWS_SYNCED_WRITE_BATCH_SIZE, strict=False):
            add_rows_synced_quota_batch(pipe, token_batch, cutoff)
    pipe.execute()


def add_limited_team_tokens(resource: QuotaResource, tokens: Mapping[str, int], cache_key: QuotaLimitingCaches) -> None:
    if not tokens:
        return
    redis_client = get_client()
    redis_client.zadd(f"{cache_key.value}{resource.value}", tokens)  # type: ignore # (zadd takes a Mapping[str, int] but the derived Union type is wrong)
    run_secondary_quota_operation(
        "add",
        lambda client: client.zadd(f"{cache_key.value}{resource.value}", tokens),  # type: ignore[arg-type]
        resource=f"{cache_key.value}{resource.value}",
    )


def remove_limited_team_tokens(resource: QuotaResource, tokens: list[str], cache_key: QuotaLimitingCaches) -> None:
    # This check exists because the * unpacking operator
    # doesn't return anything with an empty list,
    # so zrem only receives one argument and it fails.
    if not tokens:
        return

    key = f"{cache_key.value}{resource.value}"
    remove_quota_tokens(get_client(), key, tokens)
    run_secondary_quota_operation("remove", lambda client: remove_quota_tokens(client, key, tokens), resource=key)


def _read_limited_team_attributes(client: QuotaRedisClient, key: str, now_ts: float) -> list[str]:
    results = client.zrangebyscore(key, min=now_ts, max="+inf")
    return [token.decode("utf-8") for token in results]


_last_copy_limited_team_attributes: dict[tuple[QuotaResource, QuotaLimitingCaches], list[str]] = {}


@cache_for(timedelta(seconds=30), background_refresh=True)
def list_limited_team_attributes(resource: QuotaResource, cache_key: QuotaLimitingCaches) -> list[str]:
    """
    Returns a list of team attributes that are still under quota limits. Uses Redis sorted set
    where scores are expiration timestamps. Only returns attributes whose limits haven't expired yet.
    Note: this is cached for 30 seconds so it's not always up to date.
    Each refresh returns every member of the zset, so use `is_team_limited` to check one team.
    """
    key = f"{cache_key.value}{resource.value}"
    now_ts = timezone.now().timestamp()
    read_copy = partial(_read_limited_team_attributes, key=key, now_ts=now_ts)
    if not quota_reads_use_secondary():
        tokens = _read_limited_team_attributes(get_client(), key, now_ts)
        if quota_shadow_read_sampled():
            shadow_read_secondary_quota_store(
                "read_set",
                read_copy,
                lambda copy_tokens: set(tokens) != set(copy_tokens),
                function="list_limited_team_attributes",
                resource=resource.value,
                key=key,
            )
        return tokens
    try:
        tokens = read_secondary_quota_store("read_set", read_copy, resource=key)
    except SecondaryQuotaStoreUnavailable:
        # A raise here would start a refresh thread on every later call, each one captured as an exception.
        return _last_copy_limited_team_attributes.get((resource, cache_key), [])
    _last_copy_limited_team_attributes[(resource, cache_key)] = tokens
    return tokens


@cache_for(timedelta(seconds=30), background_refresh=True)
def list_shared_limited_team_attributes(resource: QuotaResource, cache_key: QuotaLimitingCaches) -> list[str]:
    """`list_limited_team_attributes` that ignores the read mode. Remote config stores its answer, so a
    failed read must raise and keep the stored config instead of storing "not limited"."""
    return _read_limited_team_attributes(get_client(), f"{cache_key.value}{resource.value}", timezone.now().timestamp())


def list_team_attributes_in_zset(resource: QuotaResource, cache_key: QuotaLimitingCaches) -> list[str]:
    """
    Returns every team attribute currently present in the Redis zset for `resource`,
    INCLUDING members whose scores have already expired. Reads Redis directly (uncached) so
    callers see same-tick mutations.
    """
    redis_client = get_client()
    results = redis_client.zrange(f"{cache_key.value}{resource.value}", 0, -1)
    return [x.decode("utf-8") for x in results]


def _get_previous_recordings_zset_tokens() -> set[str]:
    """Shared accessor for the raw recordings quota-limiter zset; see `list_team_attributes_in_zset`."""
    return set(list_team_attributes_in_zset(QuotaResource.RECORDINGS, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY))


def _get_quota_scores_for_teams(team_tokens: Sequence[str]) -> dict[tuple[QuotaResource, str], float | None]:
    lookups = [(resource, token) for resource in QuotaResource for token in team_tokens]
    pipeline = get_client().pipeline(transaction=False)
    for resource, token in lookups:
        pipeline.zscore(f"{QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value}{resource.value}", token)
    scores = pipeline.execute()
    return dict(zip(lookups, scores))


def _in_force(score: float | None, now_ts: float) -> bool:
    return score is not None and score >= now_ts


def is_team_limited(team_api_token: str, resource: QuotaResource, cache_key: QuotaLimitingCaches) -> bool:
    """Whether the team's own entry in the resource's zset is still in force.

    Reads one score instead of the whole zset. Returning the whole zset holds the shared Redis
    for time in proportion to its size, and a quota that limits every organization without an
    allowance has nearly every team in it. Expired entries stay in the zset until the quota job
    removes them, so the score must be compared with the current time.
    """
    key = f"{cache_key.value}{resource.value}"
    read_copy = lambda client: client.zscore(key, team_api_token)
    if quota_reads_use_secondary():
        try:
            score = read_secondary_quota_store("read_score", read_copy, resource=key)
        except SecondaryQuotaStoreUnavailable:
            return False
    else:
        score = get_client().zscore(key, team_api_token)
    now_ts = timezone.now().timestamp()
    limited = _in_force(score, now_ts)
    if quota_shadow_read_sampled():
        shadow_read_secondary_quota_store(
            "read_score",
            read_copy,
            lambda copy_score: _in_force(copy_score, now_ts) != limited,
            function="is_team_limited",
            resource=resource.value,
            key=key,
        )
    return limited


def _read_scores(client: QuotaRedisClient, keys: Sequence[str], token: str, *, transaction: bool) -> list[float | None]:
    pipe = client.pipeline(transaction=transaction)
    for key in keys:
        pipe.zscore(key, token)
    return execute_quota_read_pipeline(pipe)


def _limited_resources(scores: Sequence[float | None], now_ts: float) -> dict[QuotaResource, bool]:
    return {resource: _in_force(score, now_ts) for resource, score in zip(QuotaResource, scores)}


def get_fresh_team_limited_resources(team_api_token: str) -> dict[QuotaResource, bool]:
    """Limited-state for one team across every resource, in one Redis round trip."""
    now_ts = timezone.now().timestamp()
    keys = [f"{QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value}{resource.value}" for resource in QuotaResource]
    # Cluster clients reject transactional pipelines, and these keys hash to different slots.
    read_copy = partial(_read_scores, keys=keys, token=team_api_token, transaction=False)
    if quota_reads_use_secondary():
        try:
            scores = read_secondary_quota_store(
                "read_score", read_copy, resource=QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value
            )
        except SecondaryQuotaStoreUnavailable:
            return dict.fromkeys(QuotaResource, False)
    else:
        scores = _read_scores(get_client(), keys, team_api_token, transaction=True)
    limited = _limited_resources(scores, now_ts)
    if quota_shadow_read_sampled():
        shadow_read_secondary_quota_store(
            "read_score",
            read_copy,
            lambda copy_scores: _limited_resources(copy_scores, now_ts) != limited,
            function="get_fresh_team_limited_resources",
            resource="all",
            key=QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value,
        )
    return limited


def _resource_usage(summary: dict[str, Any]) -> float | None:
    """None when billing never synced the resource, so clients read unknown usage. Gate on
    `limited`: grace periods and refund offsets apply only there."""
    if not summary:
        return None
    usage = summary.get("usage")
    todays_usage = summary.get("todays_usage")
    if usage is None and todays_usage is None:
        return None
    return (usage or 0) + (todays_usage or 0)


def team_quota_snapshot(team: Team) -> dict[str, Any]:
    """Reads Redis fresh because the legacy gateway re-caches this for minutes, and the 30s memo would
    re-poison a just-invalidated entry. A deactivated org is limited only on the gateway credit buckets,
    which blocks AI spend without dropping events. Its flag limit lives in the Redis limiter, not here."""
    organization = team.organization
    org_usage = organization.usage or {}
    org_deactivated = organization.is_active is False
    if org_deactivated:
        limited_resources = dict.fromkeys(QuotaResource, False)
        limited_resources[QuotaResource.AI_CREDITS] = True
        limited_resources[QuotaResource.POSTHOG_CODE_CREDITS] = True
    else:
        limited_resources = get_fresh_team_limited_resources(team.api_token)
    limited: dict[str, dict[str, Any]] = {}
    for resource in QuotaResource:
        summary = org_usage.get(resource.value) or {}
        limited[resource.value] = {
            "limited": limited_resources[resource],
            "usage": _resource_usage(summary),
            "limit": summary.get("limit"),
        }
    for field in INFORMATIONAL_USAGE_RESOURCES:
        limited[field] = {"limited": False, "usage": _resource_usage(org_usage.get(field) or {}), "limit": None}
    return {
        "limited": limited,
        "code_usage_billing_active": not org_deactivated
        and organization.is_feature_available(AvailableFeature.POSTHOG_CODE_USAGE),
    }


def dispatch_recordings_remote_config_sync(team_ids: Iterable[int]) -> None:
    """
    Triggers a `RemoteConfig` rebuild for each team after its recordings quota-limit state
    transitions on `QUOTA_LIMITER_CACHE_KEY`. Passes `bypass_recordings_quota_cache=True` so
    the rebuild sees the just-mutated Redis state — see `list_team_attributes_in_zset`.
    """
    from posthog.tasks.remote_config import update_team_remote_config

    for team_id in team_ids:
        try:
            update_team_remote_config.apply_async(
                args=[team_id],
                kwargs={"bypass_recordings_quota_cache": True},
                countdown=35,
            )
        except Exception as e:
            capture_exception(e, {"team_id": team_id})


def is_team_over_credit_budget(team_api_token: str, resource: QuotaResource) -> bool:
    """Quota signal for an LLM-spending path billed into `resource` (an AI credit bucket). On a
    cache miss this issues a synchronous Redis read, so async callers must wrap it in
    sync_to_async."""
    return is_team_limited(team_api_token, resource, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY)


def is_team_over_ai_credit_budget(team_api_token: str) -> bool:
    return is_team_over_credit_budget(team_api_token, QuotaResource.AI_CREDITS)


def _read_limited_until_scores(
    client: QuotaRedisClient, tokens: Sequence[str], names: Sequence[str], *, transaction: bool
) -> list[float | None]:
    pipe = client.pipeline(transaction=transaction)
    for token in tokens:
        for name in names:
            pipe.zscore(f"{QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value}{name}", token)
    return execute_quota_read_pipeline(pipe)


def _limited_until(
    scores: Sequence[float | None], tokens: Sequence[str], names: Sequence[str], now_ts: float
) -> dict[str, dict[str, float]]:
    remaining = iter(scores)
    return {
        token: {
            name: float(score)
            for name, score in ((name, next(remaining)) for name in names)
            if score is not None and score >= now_ts
        }
        for token in tokens
    }


def get_teams_limited_until(
    team_api_tokens: Iterable[str], resources: Iterable[str], *, timeout_seconds: float | None = None
) -> dict[str, dict[str, float]]:
    """`timeout_seconds` bounds the connect and the read on shared Redis, for a caller that can do without the
    answer. The copy read keeps the copy client's own fixed bounds. A failed copy read raises
    `SecondaryQuotaStoreUnavailable`, because the AI gateway projection stores this answer and "not limited" would
    delete its stored blocks."""
    tokens = list(team_api_tokens)
    if not tokens:
        return {}
    names = list(resources)
    now_ts = timezone.now().timestamp()
    # Cluster clients reject transactional pipelines, and these keys hash to different slots.
    read_copy = partial(_read_limited_until_scores, tokens=tokens, names=names, transaction=False)
    if quota_reads_use_secondary():
        scores = read_secondary_quota_store(
            "read_score", read_copy, resource=QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value
        )
    else:
        shared = get_client(socket_timeout=timeout_seconds, socket_connect_timeout=timeout_seconds)
        scores = _read_limited_until_scores(shared, tokens, names, transaction=True)
    limited_until = _limited_until(scores, tokens, names, now_ts)
    if quota_shadow_read_sampled():
        shadow_read_secondary_quota_store(
            "read_score",
            read_copy,
            lambda copy_scores: _limited_until(copy_scores, tokens, names, now_ts) != limited_until,
            function="get_teams_limited_until",
            resource=",".join(names),
            key=QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value,
        )
    return limited_until


def get_team_limited_until(
    team_api_token: str, resources: Iterable[str], *, timeout_seconds: float | None = None
) -> dict[str, float]:
    return get_teams_limited_until([team_api_token], resources, timeout_seconds=timeout_seconds)[team_api_token]


_LLM_GATEWAY_PROJECTION_BATCH = 500


def _project_llm_gateway_quota_for_org(organization: Organization) -> None:
    """Best-effort because the billing GET reaches this: an enqueue failure must not fail the update."""
    if not settings.AI_GATEWAY_REDIS_URL:
        return
    try:
        from posthog.tasks.team_llm_gateway_quota import project_org_llm_gateway_quota_task  # noqa: PLC0415

        project_org_llm_gateway_quota_task.delay(str(organization.id))
    except Exception as e:
        capture_exception(e)


def _project_llm_gateway_quota_for_tokens(tokens: Iterable[str]) -> None:
    """Enqueued so the all-orgs run never waits on the ai-gateway Redis; the reconcile heals a lost batch."""
    if not settings.AI_GATEWAY_REDIS_URL:
        return
    from posthog.tasks.team_llm_gateway_quota import project_teams_llm_gateway_quota_task  # noqa: PLC0415

    token_list = sorted({token for token in tokens if token})
    for start in range(0, len(token_list), _LLM_GATEWAY_PROJECTION_BATCH):
        try:
            project_teams_llm_gateway_quota_task.delay(token_list[start : start + _LLM_GATEWAY_PROJECTION_BATCH])
        except Exception as e:
            capture_exception(e)


# -------------------------------------------------------------------------------------------------
# MAIN FUNCTIONS
# -------------------------------------------------------------------------------------------------


def _signals_credited_refund_offset(organization: Organization, resource: QuotaResource, over_limit: bool) -> int:
    """Quota offset for credited-path signals PR refunds, in signals credits.

    A credited refund fixes the money (a Stripe balance credit) but not the free-tier slot:
    billing's stored usage — what `usage_summary.signals_credits.usage` syncs from — still
    contains the refunded units, and signals has no grace period, so an over-limit org silently
    stops self-driving. This offset frees the slot posthog-side. Excluded-path refunds need
    nothing here: the same billing query drives `todays_usage`, so they drop out at the source.

    Only consulted when the org is at/over the limit before the offset, so the DB query fires for
    the handful of orgs that would otherwise be limited — not once per org in the all-orgs cron.
    The offset lives ONLY in the boolean limiting decision; the `todays_usage` written back into
    `organization.usage` stays truthful.
    """
    if resource != QuotaResource.SIGNALS_CREDITS or not over_limit:
        return 0
    period = (organization.usage or {}).get("period")
    if not period or len(period) < 2:
        return 0
    period_start = dateutil.parser.isoparse(period[0])
    period_end = dateutil.parser.isoparse(period[1])
    return get_signals_credited_refund_credits_for_org(organization.id, period_start, period_end)


@lru_cache(maxsize=8192)
def _period_timestamp(value: str) -> int:
    return round(dateutil.parser.isoparse(value).timestamp())


def _quota_usage(organization_usage: Mapping[str, Any], resource_usage: Mapping[str, Any]) -> int:
    """
    Billing's total plus PostHog's counts for the days that the total does not include.

    Billing's total covers its billing period through `billing_latest_usage_report_date`, and no day
    when that date is None. Without the stamp, or before a quota run stores `daily_usage`, PostHog
    cannot tell which days the total covers, so the result is billing's total plus `todays_usage`.
    """
    billing_total = resource_usage.get("usage") or 0
    daily_usage = resource_usage.get(DAILY_USAGE_FIELD)
    period = organization_usage.get("period")
    if "billing_latest_usage_report_date" not in organization_usage or daily_usage is None or not period:
        return billing_total + (resource_usage.get("todays_usage") or 0)
    first_lacking_day = dateutil.parser.isoparse(period[0]).date()
    latest_report_date = organization_usage["billing_latest_usage_report_date"]
    if latest_report_date is not None:
        first_lacking_day = max(
            first_lacking_day, dateutil.parser.isoparse(latest_report_date).date() + timedelta(days=1)
        )
    return billing_total + sum(
        count for day, count in daily_usage.items() if date.fromisoformat(day) >= first_lacking_day
    )


def _has_usage(organization: Organization, resource: QuotaResource) -> bool:
    """Whether the organization has used any of the resource.

    A limit can be set without it: a zero allowance limits an organization that has used nothing,
    and a deactivated organization gets no flags even when it has no usage at all.
    """
    usage = organization.usage or {}
    return _quota_usage(usage, usage.get(resource.value) or {}) > 0


def _daily_usage(
    stored: Mapping[str, int] | None, *, today: date, todays_count: int, yesterdays_count: int | None
) -> dict[str, int]:
    """
    Today's count and yesterday's count, keyed by date.

    Without a finished count for yesterday, the stored count for yesterday stays.
    """
    yesterday = (today - timedelta(days=1)).isoformat()
    if yesterdays_count is None:
        yesterdays_count = (stored or {}).get(yesterday, 0)
    return {day: count for day, count in ((yesterday, yesterdays_count), (today.isoformat(), todays_count)) if count}


def _deactivated_org_flags_limited_until() -> int:
    return int((get_current_day().end + timedelta(days=DEACTIVATED_ORG_FLAGS_LIMIT_DAYS)).timestamp())


def sync_deactivated_org_flags_limit(organization: Organization) -> None:
    """Stops or resumes flag requests as soon as is_active changes, ahead of the next quota run.

    Reactivation removes the entry instead of recalculating: a leftover deactivation entry would read
    as an earlier billing limit and end a flag grace period. The next quota run restores a billing limit.
    """
    tokens = [token for token in organization.teams.values_list("api_token", flat=True) if token]
    if organization.is_active is False:
        add_limited_team_tokens(
            QuotaResource.FEATURE_FLAG_REQUESTS,
            dict.fromkeys(tokens, _deactivated_org_flags_limited_until()),
            QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY,
        )
    else:
        remove_limited_team_tokens(
            QuotaResource.FEATURE_FLAG_REQUESTS, tokens, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY
        )


def org_quota_limited_until(
    organization: Organization,
    resource: QuotaResource,
    previously_quota_limited_team_tokens: Collection[str],
    team_tokens: Sequence[str] | None = None,
    *,
    batch: QuotaUsageBatch | None = None,
) -> Optional[OrgQuotaLimitingInformation]:
    report_action = batch.report_action if batch is not None else report_organization_action
    # Derived from is_active on every call and never stored in usage, so reactivation lifts the limit.
    if resource == QuotaResource.FEATURE_FLAG_REQUESTS and organization.is_active is False:
        return {"quota_limited_until": _deactivated_org_flags_limited_until(), "quota_limiting_suspended_until": None}
    if not organization.usage:
        return None

    summary = organization.usage.get(resource.value, {})
    if not summary:
        return None
    current_usage = _quota_usage(organization.usage, summary)
    limit = summary.get("limit")
    if resource in {QuotaResource.SIGNALS_CREDITS, QuotaResource.SIGNALS_SPEND_CREDITS}:
        if resource != self_driving_quota_resource(organization):
            limit = None
    quota_limited_until = summary.get("quota_limited_until", None)
    quota_limiting_suspended_until = summary.get("quota_limiting_suspended_until", None)

    if limit is None:
        if quota_limiting_suspended_until is not None or quota_limited_until is not None:
            report_action(
                organization,
                "org_quota_limited_until",
                properties={
                    "event": "limit removed",
                    "current_usage": current_usage,
                    "resource": resource.value,
                    "quota_limited_until": quota_limited_until,
                    "quota_limiting_suspended_until": quota_limiting_suspended_until,
                },
            )
            update_organization_usage_fields(
                organization,
                resource,
                {"quota_limited_until": None, "quota_limiting_suspended_until": None},
                batch=batch,
            )
        return None

    # Credited-path signals PR refunds free the org's quota slot posthog-side (billing's stored
    # usage still contains the refunded units). Consulted only when the raw comparison is already
    # at/over the limit, so the DB query fires for the handful of orgs that would otherwise be
    # limited. Surfaced on every quota event below for debuggability of refund-affected decisions.
    refund_offset = _signals_credited_refund_offset(
        organization,
        resource,
        limit is not None and current_usage >= limit + OVERAGE_BUFFER[resource],
    )
    if (
        resource in {QuotaResource.SIGNALS_CREDITS, QuotaResource.SIGNALS_SPEND_CREDITS}
        and current_usage - refund_offset < limit
    ):
        active_persisted_limit = quota_limited_until is not None and quota_limited_until > timezone.now().timestamp()
        if team_tokens is None and previously_quota_limited_team_tokens and not active_persisted_limit:
            team_tokens = get_team_attribute_by_quota_resource(organization)
        was_limited = active_persisted_limit or any(
            token in previously_quota_limited_team_tokens for token in (team_tokens or [])
        )
        if was_limited:
            # Midnight resets today's count before billing necessarily includes yesterday's PRs.
            # Verify the whole period before releasing a block; keep billing-owned counters intact.
            period_start = dateutil.parser.isoparse(organization.usage["period"][0])
            period_end = dateutil.parser.isoparse(organization.usage["period"][1])
            try:
                period_usage = get_self_driving_credits_used_in_period_for_org(
                    organization.id,
                    period_start,
                    period_end,
                    spend_billing=resource == QuotaResource.SIGNALS_SPEND_CREDITS,
                )
            except Exception as error:
                capture_exception(error, {"organization_id": str(organization.id)})
                return {
                    "quota_limited_until": (
                        quota_limited_until if active_persisted_limit else round(period_end.timestamp())
                    ),
                    "quota_limiting_suspended_until": None,
                }
            current_usage = max(current_usage, period_usage)

            refund_offset = _signals_credited_refund_offset(organization, resource, current_usage >= limit)

    refund_offset_properties = {"signals_refund_offset": refund_offset} if refund_offset else {}

    is_over_limit = current_usage - refund_offset >= limit + OVERAGE_BUFFER[resource]
    billing_period_start = _period_timestamp(organization.usage["period"][0])
    billing_period_end = _period_timestamp(organization.usage["period"][1])

    # - customer_trust_scores can be empty {} for orgs not yet synced from billing. Default to 0 (no grace period)
    # - customer_trust_scores in posthog_organization use usage_key values (matching QuotaResource values)
    # - The billing service stores trust scores by product_key, but billing_manager.py translates them to usage_key
    #   when syncing billing_customer to posthog_organization
    trust_score = organization.customer_trust_scores.get(resource.value) if organization.customer_trust_scores else 0

    # Flow for checking quota limits:
    # 1. ignore the limits
    #       a. not over limit
    #       b. 'never_drop_data' set
    #       c. feature flag to retain data past quota limit
    # 2. limit the org
    #       a. already being limited
    #       b. no trust score
    #       b. low trust (3)
    # 3. add quote suspension
    #       a. medium / medium high trust (7, 10)

    # 1a. not over limit
    if not is_over_limit:
        if quota_limiting_suspended_until or quota_limited_until:
            # If they are not over limit, we want to remove the suspension if it exists
            report_action(
                organization,
                "org_quota_limited_until",
                properties={
                    "event": "suspension removed",
                    "current_usage": current_usage,
                    **refund_offset_properties,
                    "resource": resource.value,
                    "quota_limiting_suspended_until": quota_limiting_suspended_until,
                },
            )
            update_organization_usage_fields(
                organization,
                resource,
                {"quota_limited_until": None, "quota_limiting_suspended_until": None},
                batch=batch,
            )
        return None

    # 1b. never drop
    if resource not in GRACE_PERIOD_EXEMPT_RESOURCES and organization.never_drop_data:
        report_action(
            organization,
            "org_quota_limited_until",
            properties={
                "event": "ignored",
                "current_usage": current_usage,
                **refund_offset_properties,
                "resource": resource.value,
                "never_drop_data": organization.never_drop_data,
                "trust_score": trust_score,
            },
        )
        update_organization_usage_fields(
            organization, resource, {"quota_limited_until": None, "quota_limiting_suspended_until": None}, batch=batch
        )
        return None

    if team_tokens is None:
        team_tokens = get_team_attribute_by_quota_resource(organization)
    team_being_limited = any(x in previously_quota_limited_team_tokens for x in team_tokens)

    # 2a. already being limited
    if team_being_limited or quota_limited_until:
        # They are already being limited, do not update their status.
        report_action(
            organization,
            "org_quota_limited_until",
            properties={
                "event": "already limited",
                "current_usage": current_usage,
                **refund_offset_properties,
                "resource": resource.value,
                "quota_limited_until": billing_period_end,
                "quota_limiting_suspended_until": quota_limiting_suspended_until,
            },
        )
        update_organization_usage_fields(
            organization,
            resource,
            {"quota_limited_until": billing_period_end, "quota_limiting_suspended_until": None},
            batch=batch,
        )
        return {
            "quota_limited_until": billing_period_end,
            "quota_limiting_suspended_until": None,
        }

    # 1c. feature flag to retain data past quota limit
    # Note: this is rarely used but we want to keep it around for now and this is after check if they are already being limited
    if posthoganalytics.feature_enabled(
        QUOTA_LIMIT_DATA_RETENTION_FLAG,
        str(organization.id),
        groups={"organization": str(organization.id)},
        group_properties={"organization": {"id": str(organization.id)}},
    ):
        # Don't drop data for this org but record that they would have been limited.
        report_action(
            organization,
            "org_quota_limited_until",
            properties={
                "event": "ignored",
                "current_usage": current_usage,
                **refund_offset_properties,
                "resource": resource.value,
                "feature_flag": QUOTA_LIMIT_DATA_RETENTION_FLAG,
            },
        )
        update_organization_usage_fields(
            organization, resource, {"quota_limited_until": None, "quota_limiting_suspended_until": None}, batch=batch
        )
        return None

    today_end = get_current_day().end

    # Set minimum grace period for specific resources
    minimum_grace_period = 0
    if resource == QuotaResource.FEATURE_FLAG_REQUESTS:
        minimum_grace_period = FEATURE_FLAGS_GRACE_PERIOD_DAYS

    # Now we check the trust score
    # These trust score levels are defined in billing::customer::TrustScores.
    # Please keep the logic and levels in sync with what is defined in billing.

    # 2b. no trust score
    if (not trust_score or resource in GRACE_PERIOD_EXEMPT_RESOURCES) and minimum_grace_period == 0:
        # Set them to the default trust score and immediately limit
        if trust_score is None:
            organization.customer_trust_scores = {**(organization.customer_trust_scores or {}), resource.value: 0}
            organization.save(update_fields=["customer_trust_scores"])

        report_action(
            organization,
            "org_quota_limited_until",
            properties={
                "event": "suspended",
                "current_usage": current_usage,
                **refund_offset_properties,
                "resource": resource.value,
                "trust_score": trust_score,
            },
        )
        update_organization_usage_fields(
            organization,
            resource,
            {"quota_limited_until": billing_period_end, "quota_limiting_suspended_until": None},
            batch=batch,
        )
        return {
            "quota_limited_until": billing_period_end,
            "quota_limiting_suspended_until": None,
        }

    # 2c. low trust
    elif trust_score == 3 and minimum_grace_period == 0:
        # Low trust, immediately limit
        report_action(
            organization,
            "org_quota_limited_until",
            properties={
                "event": "suspended",
                "current_usage": current_usage,
                **refund_offset_properties,
                "resource": resource.value,
                "trust_score": trust_score,
            },
        )
        update_organization_usage_fields(
            organization,
            resource,
            {"quota_limited_until": billing_period_end, "quota_limiting_suspended_until": None},
            batch=batch,
        )
        return {
            "quota_limited_until": billing_period_end,
            "quota_limiting_suspended_until": None,
        }

    # 3. medium / medium high / high trust
    elif trust_score in [7, 10, 15] or minimum_grace_period > 0:
        trust_score_grace_period = GRACE_PERIOD_DAYS.get(trust_score, 0)
        grace_period_days = max(trust_score_grace_period, minimum_grace_period)

        # If the suspension is expired or never set, we want to suspend the limit for a grace period
        if not quota_limiting_suspended_until or (
            (datetime.fromtimestamp(quota_limiting_suspended_until) - timedelta(grace_period_days)).timestamp()
            < billing_period_start
        ):
            report_action(
                organization,
                "org_quota_limited_until",
                properties={
                    "event": "suspended",
                    "current_usage": current_usage,
                    **refund_offset_properties,
                    "resource": resource.value,
                    "grace_period_days": grace_period_days,
                    "trust_score": trust_score,
                    "trust_score_grace_period": trust_score_grace_period,
                    "minimum_grace_period": minimum_grace_period,
                    "usage": organization.usage,
                    "summary": summary,
                    "organization_id": organization.id,
                    "quota_limiting_suspended_until": quota_limiting_suspended_until,
                    "billing_period_start": billing_period_start,
                    "billing_period_end": billing_period_end,
                    "if_check": not quota_limiting_suspended_until
                    or (
                        (
                            (
                                datetime.fromtimestamp(quota_limiting_suspended_until) - timedelta(grace_period_days)
                            ).timestamp()
                            < billing_period_start
                        )
                        if quota_limiting_suspended_until
                        else "no quota_limiting_suspended_until"
                    ),
                    "if_check_2": (
                        (
                            datetime.fromtimestamp(quota_limiting_suspended_until) - timedelta(grace_period_days)
                        ).timestamp()
                        if quota_limiting_suspended_until
                        else "no quota_limiting_suspended_until"
                    ),
                    "if_check_3": (
                        (
                            (
                                datetime.fromtimestamp(quota_limiting_suspended_until) - timedelta(grace_period_days)
                            ).timestamp()
                            < billing_period_start
                        )
                        if quota_limiting_suspended_until
                        else "no quota_limiting_suspended_until"
                    ),
                },
            )
            quota_limiting_suspended_until = round((today_end + timedelta(days=grace_period_days)).timestamp())
            update_organization_usage_fields(
                organization,
                resource,
                {"quota_limited_until": None, "quota_limiting_suspended_until": quota_limiting_suspended_until},
                batch=batch,
            )
            return {
                "quota_limited_until": None,
                "quota_limiting_suspended_until": quota_limiting_suspended_until,
            }

        elif today_end.timestamp() <= quota_limiting_suspended_until:
            # If the suspension is still active (after today's end), we want to return the existing suspension date
            report_action(
                organization,
                "org_quota_limited_until",
                properties={
                    "event": "suspension not expired",
                    "current_usage": current_usage,
                    **refund_offset_properties,
                    "resource": resource.value,
                    "quota_limiting_suspended_until": quota_limiting_suspended_until,
                },
            )
            update_organization_usage_fields(
                organization,
                resource,
                {"quota_limited_until": None, "quota_limiting_suspended_until": quota_limiting_suspended_until},
                batch=batch,
            )
            return {
                "quota_limited_until": None,
                "quota_limiting_suspended_until": quota_limiting_suspended_until,
            }
        else:
            # If the suspension is expired, we want to limit the org
            report_action(
                organization,
                "org_quota_limited_until",
                properties={
                    "event": "suspended expired",
                    "current_usage": current_usage,
                    **refund_offset_properties,
                    "resource": resource.value,
                },
            )
            update_organization_usage_fields(
                organization,
                resource,
                {"quota_limited_until": billing_period_end, "quota_limiting_suspended_until": None},
                batch=batch,
            )
            return {
                "quota_limited_until": billing_period_end,
                "quota_limiting_suspended_until": None,
            }
    else:
        # Should never reach here - return the default behavior just to be safe
        update_organization_usage_fields(
            organization,
            resource,
            {"quota_limited_until": billing_period_end, "quota_limiting_suspended_until": None},
            batch=batch,
        )
        return {
            "quota_limited_until": billing_period_end,
            "quota_limiting_suspended_until": None,
        }


def update_org_billing_quotas(organization: Organization):
    """
    This method is basically update_all_orgs_billing_quotas but for a single org. It's called more often
    when the user loads the billing page and when usage reports are run.
    """
    today_end = get_current_day().end
    if not organization.usage:
        return None

    teams_by_token: dict[str, int] = {
        api_token: team_id for team_id, api_token in organization.teams.values_list("id", "api_token") if api_token
    }
    team_attributes: list[str] = list(teams_by_token.keys())
    if not team_attributes:
        logger.debug("quota_limiting_no_team_tokens", organization_id=str(organization.id))
    team_attributes_set: set[str] = set(team_attributes)
    now_ts = timezone.now().timestamp()
    quota_scores = _get_quota_scores_for_teams(team_attributes)
    # Removing an expired entry still needs to refresh the recording configuration.
    prev_recordings_zset_tokens = {
        token for token in team_attributes if quota_scores[(QuotaResource.RECORDINGS, token)] is not None
    }
    recordings_transitioned_team_ids: set[int] = set()

    for resource in QuotaResource:
        previously_quota_limited_team_tokens = [
            token
            for token in team_attributes
            if (score := quota_scores[(resource, token)]) is not None and score >= now_ts
        ]

        # Get the quota limiting information (e.g. {"quota_limited_until": 1737867600, "quota_limiting_suspended_until": 1737867600})
        result = org_quota_limited_until(
            organization,
            resource,
            previously_quota_limited_team_tokens,
            team_attributes,
        )

        if resource == QuotaResource.RECORDINGS:
            now_limited_for_recordings = bool(result and result.get("quota_limited_until"))
            now_limited_tokens: set[str] = team_attributes_set if now_limited_for_recordings else set()
            for token in prev_recordings_zset_tokens ^ now_limited_tokens:
                team_id = teams_by_token.get(token)
                if team_id is not None:
                    recordings_transitioned_team_ids.add(team_id)

        if result:
            quota_limited_until = result.get("quota_limited_until")
            limiting_suspended_until = result.get("quota_limiting_suspended_until")

            if quota_limited_until:
                add_limited_team_tokens(
                    resource,
                    dict.fromkeys(team_attributes, quota_limited_until),
                    QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY,
                )
            elif limiting_suspended_until and limiting_suspended_until >= today_end.timestamp():
                add_limited_team_tokens(
                    resource,
                    dict.fromkeys(team_attributes, limiting_suspended_until),
                    QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY,
                )
            else:
                remove_limited_team_tokens(resource, team_attributes, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY)
                remove_limited_team_tokens(resource, team_attributes, QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY)
        else:
            remove_limited_team_tokens(resource, team_attributes, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY)
            remove_limited_team_tokens(resource, team_attributes, QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY)

    if recordings_transitioned_team_ids:
        dispatch_recordings_remote_config_sync(recordings_transitioned_team_ids)

    _project_llm_gateway_quota_for_org(organization)


def refresh_org_self_driving_quota(organization_id: str) -> None:
    """Recompute one org's live `signals_credits` usage for today and re-evaluate its quota limits.

    Dispatched when a self-driving implementation run records its first PR URL (the billable moment), so
    the Redis limited flag can flip within seconds of the PR that crosses the limit. Without this,
    `update_org_billing_quotas` reads the `todays_usage` value patched by the last quota cron tick,
    which by definition predates the PR that just landed — the cron (every 15 minutes) remains the
    backstop for orgs that cross the limit without a PR event.

    Concurrent refreshes for one org (two PRs landing close together) are serialized on the org
    row, and this path only ever raises `todays_usage` and today's count in `daily_usage`: it fires
    exclusively because a PR landed, so a slower refresh that counted usage before a newer PR must
    not overwrite the fresher value and momentarily unpause the org. Decreases (refunds, cron corrections) stay the cron's job.

    Scope caveat: the recount covers today's UTC window keyed on the implementation run's
    `created_at`, so a PR recorded after midnight by a run created before midnight falls in
    yesterday's window and is invisible to this refresh and to the cron. It reaches enforcement
    hours later, when the previous day's usage report lands in `organization.usage`; billing
    itself stays correct because that report queries yesterday's window with the PR present.
    """
    organization = Organization.objects.filter(id=organization_id).first()
    if organization is None or not organization.usage:
        return
    if not organization.usage.get(QuotaResource.SIGNALS_CREDITS.value):
        return

    # The billing count runs outside the lock so the hot organization row is locked only for
    # the compare-and-patch; the monotonic guard below makes a stale count harmless.
    period = get_current_day()
    todays_credits = get_self_driving_credits_used_in_period_for_org(organization.id, period.start, period.end)

    with transaction.atomic():
        # filter().first() like the precheck above: the org can be deleted between the two
        # reads, and a deleted org needs no refresh rather than a DoesNotExist from the task.
        organization = Organization.objects.select_for_update().filter(id=organization_id).first()
        if organization is None:
            return
        resource_usage = (organization.usage or {}).get(QuotaResource.SIGNALS_CREDITS.value)
        if not resource_usage:
            return
        ops: list[tuple[list[str], Any]] = []
        if todays_credits > (resource_usage.get("todays_usage") or 0):
            resource_usage["todays_usage"] = todays_credits
            ops.append(([QuotaResource.SIGNALS_CREDITS.value, "todays_usage"], todays_credits))
        stored_daily_usage = resource_usage.get(DAILY_USAGE_FIELD)
        today = period.start.date()
        if stored_daily_usage is not None and todays_credits > stored_daily_usage.get(today.isoformat(), 0):
            daily_usage = _daily_usage(
                stored_daily_usage, today=today, todays_count=todays_credits, yesterdays_count=None
            )
            resource_usage[DAILY_USAGE_FIELD] = daily_usage
            ops.append(([QuotaResource.SIGNALS_CREDITS.value, DAILY_USAGE_FIELD], daily_usage))
        _patch_organization_usage_jsonb(organization, ops)
    # Evaluate from the freshest committed usage, not this task's snapshot: a newer concurrent
    # refresh may have written a higher value while we held or waited on the lock.
    organization.refresh_from_db(fields=["usage"])
    update_org_billing_quotas(organization)


def set_org_usage_summary(
    organization: Organization,
    new_usage: Optional[OrganizationUsageInfo] = None,
    todays_usage: Optional[UsageCounters] = None,
) -> bool:
    # TRICKY: We don't want to overwrite the "todays_usage" value unless the usage from the billing service is different than what we have locally.
    # Also we want to return if anything changed so that the caller can update redis

    has_changed = False
    new_usage = new_usage or cast(Optional[OrganizationUsageInfo], organization.usage)
    original_usage = cast(dict, copy.deepcopy(organization.usage)) if organization.usage else {}

    if not new_usage:
        # If we are not setting it and it doesn't exist we can't update it
        return False

    new_usage = copy.deepcopy(new_usage)

    for resource in QuotaResource:
        field = resource.value
        original_field_usage = original_usage.get(field, {}) if original_usage else {}
        resource_usage = cast(dict, new_usage.get(field, {"limit": None, "usage": 0, "todays_usage": 0}))

        if not resource_usage:
            continue

        # Preserve quota_limited_until and quota_limiting_suspended_until if it exists
        if (
            original_field_usage
            and "quota_limited_until" in original_field_usage
            and "quota_limited_until" not in resource_usage
        ):
            resource_usage["quota_limited_until"] = original_field_usage["quota_limited_until"]
        if (
            original_field_usage
            and "quota_limiting_suspended_until" in original_field_usage
            and "quota_limiting_suspended_until" not in resource_usage
        ):
            resource_usage["quota_limiting_suspended_until"] = original_field_usage["quota_limiting_suspended_until"]
        # Billing's summary never carries daily_usage, so a billing status keeps PostHog's counts.
        if original_field_usage and DAILY_USAGE_FIELD in original_field_usage:
            resource_usage[DAILY_USAGE_FIELD] = original_field_usage[DAILY_USAGE_FIELD]

        if todays_usage:
            resource_usage["todays_usage"] = todays_usage.get(field, 0)
        else:
            # TRICKY: If we are not explicitly setting todays_usage, we want to reset it to 0 IF the incoming new_usage is different
            original_usage_value = original_field_usage.get("usage") if original_field_usage else None
            if original_usage_value != resource_usage.get("usage"):
                resource_usage["todays_usage"] = 0
            else:
                todays_usage_value = original_field_usage.get("todays_usage", 0) if original_field_usage else 0
                resource_usage["todays_usage"] = todays_usage_value

    _merge_informational_usage_summary(cast(dict, new_usage), original_usage, todays_usage)

    # update_org_details writes these after this comparison, so keep the stored values here.
    for key in BILLING_STATUS_STAMP_KEYS:
        if key in original_usage and key not in new_usage:
            cast(dict, new_usage)[key] = original_usage[key]

    has_changed = new_usage != organization.usage
    organization.usage = new_usage

    return has_changed


def _merge_informational_usage_summary(
    new_usage: dict[str, Any], original_usage: dict[str, Any], todays_usage: Optional[UsageCounters]
) -> None:
    for field in INFORMATIONAL_USAGE_RESOURCES:
        original_field_usage = original_usage.get(field, {})
        resource_usage = new_usage.get(field)

        if not resource_usage:
            if original_field_usage:
                new_usage[field] = original_field_usage
            else:
                # Billing omitted the component and there's no last-known value: drop the
                # empty placeholder OrganizationUsageInfo construction left behind rather
                # than writing `{}` into every org's usage dict.
                new_usage.pop(field, None)
            continue

        if todays_usage:
            resource_usage["todays_usage"] = todays_usage.get(field, 0)
        elif original_field_usage.get("usage") != resource_usage.get("usage"):
            resource_usage["todays_usage"] = 0
        else:
            resource_usage["todays_usage"] = original_field_usage.get("todays_usage", 0)


def _patch_organization_usage_jsonb(
    organization: Organization, ops: Sequence[tuple[list[str], Any]], *, batch: QuotaUsageBatch | None = None
) -> None:
    """
    Applies a sequence of partial-write operations to `posthog_organization.usage` for
    one row, composing them into a single nested `jsonb_set` / `#-` expression so that
    only the targeted paths are touched and billing-owned siblings (e.g. `usage`,
    `limit`, `period`) are preserved against stale in-memory snapshots.

    Each op is `(path, value)`: a `None` value deletes the path, anything else sets it
    (json-encoded). The UPDATE goes through the ORM via `RawSQL`, so the table name
    comes from `Organization._meta.db_table` rather than being hardcoded. Like
    `QuerySet.update()` this bypasses model signals — callers must mirror in-memory
    state separately if they need it visible later in the same request/cron iteration.
    """
    if not ops:
        return

    if batch is not None:
        batch.patch(organization, ops)
        return

    sql_expr = "usage"
    params: list[Any] = []
    for path, value in ops:
        if value is None:
            sql_expr = f"({sql_expr}) #- %s::text[]"
            params.append(path)
        else:
            sql_expr = f"jsonb_set({sql_expr}, %s::text[], %s::jsonb)"
            params.append(path)
            params.append(json.dumps(value))

    # nosemgrep: python.django.security.audit.raw-query.avoid-raw-sql (sql_expr is built from fixed jsonb_set/#- templates; all dynamic values flow through %s params)
    Organization.objects.filter(id=organization.id).update(usage=RawSQL(sql_expr, params))


def _patch_todays_usage(
    organization: Organization,
    todays_report: "UsageCounters",
    *,
    today: date,
    finished_yesterday: Mapping[str, int] | None,
    batch: QuotaUsageBatch | None = None,
) -> bool:
    """
    Cron-only: patches `usage[resource].todays_usage` for each current usage resource where the
    org has a non-empty resource dict. Mutates `organization.usage` in-memory and emits a
    single targeted UPDATE via `_patch_organization_usage_jsonb` so billing-owned fields
    (`usage`, `limit`, `period`) are not clobbered by stale snapshots. Returns True if
    any value changed.

    The same UPDATE stores `daily_usage` for each quota resource: today's count, and yesterday's
    count under yesterday's date. The first run of each day passes yesterday's finished counts in
    `finished_yesterday`. Later runs pass None and keep the stored count for yesterday.
    """
    if not organization.usage:
        return False

    ops: list[tuple[list[str], Any]] = []

    for resource in QuotaResource:
        _append_todays_usage_patch(organization, todays_report, resource.value, ops)
        yesterdays_count = None if finished_yesterday is None else finished_yesterday.get(resource.value, 0)
        _append_daily_usage_patch(
            organization,
            resource.value,
            ops,
            today=today,
            todays_count=cast(dict[str, int], todays_report)[resource.value],
            yesterdays_count=yesterdays_count,
        )
    for field in INFORMATIONAL_USAGE_RESOURCES:
        _append_todays_usage_patch(organization, todays_report, field, ops)

    if not ops:
        return False

    _patch_organization_usage_jsonb(organization, ops, batch=batch)
    return True


def _append_todays_usage_patch(
    organization: Organization,
    todays_report: UsageCounters,
    field: str,
    ops: list[tuple[list[str], Any]],
) -> None:
    existing_resource = organization.usage.get(field) if organization.usage else None
    if not existing_resource:
        return

    new_todays_usage = cast(dict[str, int], todays_report)[field]
    if existing_resource.get("todays_usage") == new_todays_usage:
        return

    existing_resource["todays_usage"] = new_todays_usage
    ops.append(([field, "todays_usage"], new_todays_usage))


def _append_daily_usage_patch(
    organization: Organization,
    field: str,
    ops: list[tuple[list[str], Any]],
    *,
    today: date,
    todays_count: int,
    yesterdays_count: int | None,
) -> None:
    existing_resource = organization.usage.get(field) if organization.usage else None
    if not existing_resource:
        return

    stored = existing_resource.get(DAILY_USAGE_FIELD)
    daily_usage = _daily_usage(stored, today=today, todays_count=todays_count, yesterdays_count=yesterdays_count)
    # A missing daily_usage and an empty one give the same quota usage, so an idle organization gets no write.
    if daily_usage == (stored if stored is not None else {}):
        return

    existing_resource[DAILY_USAGE_FIELD] = daily_usage
    ops.append(([field, DAILY_USAGE_FIELD], daily_usage))


def _identify_refresh_candidates(
    orgs_by_id: dict[str, Organization],
    todays_usage_report: dict[str, "UsageCounters"],
    teams_by_org: dict[str, list[str]],
    previously_quota_limited_team_tokens: dict[str, list[str]],
    previously_quota_limiting_suspended_team_tokens: dict[str, list[str]],
    *,
    today: date,
    finished_yesterday_by_org: Mapping[str, Mapping[str, int]] | None,
    redis_indicator_lookup: dict[str, set[str]] | None = None,
) -> set[str]:
    """
    Returns the set of org ids whose quota decision could change in this run, computed
    from in-memory state only. Stale `usage` only matters for these orgs — for everyone
    else `org_quota_limited_until` short-circuits before consulting any field that could
    have moved since the queries phase, so they don't need a fresh DB read.

    An org is a candidate if any of:
      1. one of its teams is in the Redis quota-limiter set or the Redis
         quota-limiting-suspended set;
      2. its cached `usage[resource]` already carries a `quota_limited_until` or
         `quota_limiting_suspended_until` marker;
      3. it appears newly limitable from cached state: `_quota_usage` with this run's counts
         reaches `limit + buffer` for any resource.

    A resource with a zero limit and no overage buffer never makes an org a candidate. That
    limit blocks the resource at any usage, so the cached state gives the same decision.
    Signals credits are the exception, because a refund offset can lift a signals block.
    """
    # Either Redis set is reason enough to refresh, so union them once up front and
    # do a single membership check per resource below.
    if redis_indicator_lookup is None:
        redis_indicator_lookup = {
            resource.value: set(previously_quota_limited_team_tokens.get(resource.value, []))
            | set(previously_quota_limiting_suspended_team_tokens.get(resource.value, []))
            for resource in QuotaResource
        }

    candidates: set[str] = set()
    for org_id, todays_report in todays_usage_report.items():
        org = orgs_by_id.get(org_id)
        if org is None or not org.usage or not org.usage.get("period"):
            continue

        team_token_set: set[str] = set(teams_by_org.get(org_id, []))
        org_finished_yesterday = (
            None if finished_yesterday_by_org is None else finished_yesterday_by_org.get(org_id, {})
        )
        is_candidate = False

        for resource in QuotaResource:
            field = resource.value
            usage_for_resource = org.usage.get(field)
            limit = usage_for_resource.get("limit") if usage_for_resource else None
            if limit == 0 and OVERAGE_BUFFER[resource] == 0 and resource != QuotaResource.SIGNALS_CREDITS:
                continue

            # Redis check first: an org with a stale entry in either Redis set must be
            # refreshed and re-evaluated even when its `usage[resource]` is empty or
            # missing — otherwise we'd never get the chance to clear that stale entry.
            redis_tokens = redis_indicator_lookup.get(field)
            if team_token_set and redis_tokens and not team_token_set.isdisjoint(redis_tokens):
                is_candidate = True
                break

            if not usage_for_resource:
                continue

            if usage_for_resource.get("quota_limited_until") or usage_for_resource.get(
                "quota_limiting_suspended_until"
            ):
                is_candidate = True
                break

            if limit is None:
                continue
            todays_for_field = todays_report[field]  # type: ignore[literal-required]
            daily_usage = _daily_usage(
                usage_for_resource.get(DAILY_USAGE_FIELD),
                today=today,
                todays_count=todays_for_field,
                yesterdays_count=None if org_finished_yesterday is None else org_finished_yesterday.get(field, 0),
            )
            this_runs_usage = {**usage_for_resource, "todays_usage": todays_for_field, DAILY_USAGE_FIELD: daily_usage}
            if _quota_usage(org.usage, this_runs_usage) >= limit + OVERAGE_BUFFER[resource]:
                is_candidate = True
                break

        if is_candidate:
            candidates.add(org_id)

    return candidates


def _timed_query(name, fn, *args, **kwargs):
    start = time()
    result = fn(*args, **kwargs)
    logger.info(
        "quota_limiting_run", phase="query", status="done", query=name, duration_ms=round((time() - start) * 1000, 1)
    )
    return result


@frozen
class QuotaLimitingRunResult:
    quota_limited_orgs: dict[str, dict[str, int]]
    quota_limiting_suspended_orgs: dict[str, dict[str, int]]
    orgs_with_usage: dict[str, set[str]]  # by resource, the limited and suspended orgs that used any of it
    discarded_orgs: set[str]  # their decisions were discarded, so the limits they had before still stand
    stats: dict[str, float | int]


@frozen
class _QuotaUsageReports:
    usage: dict[str, UsageCounters]
    organizations: dict[str, Organization]
    team_tokens: dict[str, list[str]]


def _aggregate_quota_usage(
    teams: Sequence[Team],
    all_data: dict[str, dict[int, int]],
    *,
    offline_usage: dict[str, dict[int, int]] | None = None,
    organizations: Sequence[Organization] = (),
) -> _QuotaUsageReports:
    todays_usage_report: dict[str, UsageCounters] = {}
    orgs_by_id: dict[str, Organization] = {}
    teams_by_org: dict[str, list[str]] = {}

    # we iterate through all teams, and add their usage to the organization they belong to
    for team in teams:
        decide_requests = all_data["teams_with_decide_requests_count"].get(team.id, 0)
        local_evaluation_requests = all_data["teams_with_local_evaluation_requests_count"].get(team.id, 0)
        local_evaluation_not_modified_requests = all_data[
            "teams_with_local_evaluation_not_modified_requests_count"
        ].get(team.id, 0)

        team_report = UsageCounters(
            events=all_data["teams_with_event_count_in_period"].get(team.id, 0),
            exceptions=all_data["teams_with_exceptions_captured_in_period"].get(team.id, 0),
            recordings=all_data["teams_with_recording_count_in_period"].get(team.id, 0),
            rows_synced=all_data["teams_with_rows_synced_in_period"].get(team.id, 0),
            feature_flag_requests=billable_feature_flag_requests(
                decide=decide_requests,
                local_evaluation=local_evaluation_requests,
                local_evaluation_not_modified=local_evaluation_not_modified_requests,
            ),
            api_queries_read_bytes=all_data["teams_with_api_queries_read_bytes"].get(team.id, 0),
            survey_responses=all_data["teams_with_survey_responses_count_in_period"].get(team.id, 0),
            llm_events=all_data["teams_with_ai_event_count_in_period"].get(team.id, 0),
            mcp_events=all_data["teams_with_mcp_event_count_in_period"].get(team.id, 0),
            ai_credits=all_data["teams_with_ai_credits_used_in_period"].get(team.id, 0),
            signals_credits=all_data["teams_with_signals_credits_used_in_period"].get(team.id, 0),
            signals_spend_credits=all_data["teams_with_signals_spend_credits_used_in_period"].get(team.id, 0),
            posthog_code_credits=all_data["teams_with_posthog_code_credits_used_in_period"].get(team.id, 0),
            posthog_code_token_credits=all_data["teams_with_posthog_code_token_credits_used_in_period"].get(team.id, 0),
            sandbox_compute_credits=all_data["teams_with_sandbox_compute_credits_used_in_period"].get(team.id, 0),
            sandbox_compute_cpu_millicore_seconds=all_data[
                "teams_with_sandbox_compute_cpu_millicore_seconds_in_period"
            ].get(team.id, 0),
            sandbox_compute_memory_mib_seconds=all_data["teams_with_sandbox_compute_memory_mib_seconds_in_period"].get(
                team.id, 0
            ),
            cdp_trigger_events=all_data["teams_with_cdp_trigger_events_metrics"].get(team.id, 0),
            rows_exported=all_data["teams_with_rows_exported_in_period"].get(team.id, 0),
            workflow_emails=all_data["teams_with_workflow_emails_sent_in_period"].get(team.id, 0),
            workflow_push=all_data["teams_with_workflow_push_sent_in_period"].get(team.id, 0),
            workflow_destinations_dispatched=all_data["teams_with_workflow_destinations_in_period"].get(team.id, 0),
            logs_mb_ingested=all_data["teams_with_logs_mb_in_period"].get(team.id, 0),
            replay_vision_credits=all_data["teams_with_replay_vision_credits_used_in_period"].get(team.id, 0),
        )

        org_id = str(team.organization.id)

        if org_id not in todays_usage_report:
            orgs_by_id[org_id] = team.organization
            todays_usage_report[org_id] = team_report.copy()
        else:
            org_report = todays_usage_report[org_id]
            for field in team_report:
                org_report[field] += team_report[field]  # type: ignore

        if team.api_token:
            teams_by_org.setdefault(org_id, []).append(team.api_token)

    for organization in organizations:
        org_id = str(organization.id)
        orgs_by_id.setdefault(org_id, organization)
        todays_usage_report.setdefault(org_id, cast(UsageCounters, dict.fromkeys(UsageCounters.__annotations__, 0)))
    for org_id, report in todays_usage_report.items():
        report["llm_events"] += sum((offline_usage or {}).get(org_id, {}).values())
    return _QuotaUsageReports(usage=todays_usage_report, organizations=orgs_by_id, team_tokens=teams_by_org)


def _iter_quota_organizations(
    teams: Iterable[Team], offline_usage: dict[str, dict[int, int]]
) -> Iterator[tuple[Organization, list[Team]]]:
    seen: set[str] = set()
    for organization_id, group in groupby(teams, key=lambda team: team.organization_id):
        org_teams = list(group)
        seen.add(str(organization_id))
        yield org_teams[0].organization, org_teams
    organizations = (
        Organization.objects.filter(id__in=offline_usage.keys() - seen)
        .only("id", "usage", "created_at", "never_drop_data", "customer_trust_scores", "customer_id", "is_active")
        .order_by("id")
    )
    # Buffer each page because quota updates close database connections between batches.
    page = organizations
    while batch := list(page[:QUOTA_ORGANIZATION_BATCH_SIZE]):
        for organization in batch:
            yield organization, []
        if len(batch) < QUOTA_ORGANIZATION_BATCH_SIZE:
            return
        page = organizations.filter(id__gt=batch[-1].id)


QUOTA_USAGE_COUNTERS = (
    UsageCounter.EVENTS,
    UsageCounter.EXCEPTIONS,
    UsageCounter.RECORDINGS,
    UsageCounter.FEATURE_FLAG_REQUESTS,
    UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_REQUESTS,
    UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_NOT_MODIFIED_REQUESTS,
    UsageCounter.CDP_INVOCATIONS,
    UsageCounter.SURVEY_RESPONSES,
    UsageCounter.AI_EVENTS,
    UsageCounter.WORKFLOW_EMAILS,
    UsageCounter.WORKFLOW_PUSH,
    UsageCounter.WORKFLOW_INVOCATIONS,
    UsageCounter.ROWS_SYNCED,
    UsageCounter.ROWS_EXPORTED,
    UsageCounter.LOGS_BYTES,
    UsageCounter.AI_CREDITS,
    UsageCounter.SIGNALS_CREDITS,
    UsageCounter.SIGNALS_SPEND_CREDITS,
    UsageCounter.POSTHOG_CODE_CREDITS,
    UsageCounter.SANDBOX_COMPUTE_CREDITS,
    UsageCounter.REPLAY_VISION_CREDITS,
)


@frozen
class _QuotaUsageCounts:
    # Counter name to team id to count.
    by_team: dict[str, dict[int, int]]
    offline_by_org: dict[str, dict[int, int]]


def _fetch_quota_usage_counts(service: UsageCounterService, period: DayRange) -> _QuotaUsageCounts:
    plan = UsageCounterPlan(
        period=period, caller="quota_limiting", modes=dict.fromkeys(QUOTA_USAGE_COUNTERS, UsageCounterMode.LEGACY)
    )
    offline_usage = _timed_query(
        "offline_evaluation_usage", get_offline_evaluation_usage, period.start, period.start + timedelta(days=1)
    )
    counter_report = _timed_query("usage_counters", service.fetch_report, period, plan=plan)

    api_queries_usage = _timed_query(
        "api_queries_metrics", get_teams_with_api_queries_metrics, period.start, period.end
    )
    token_credits = dict(counter_report.counts[UsageCounter.POSTHOG_CODE_CREDITS])
    compute_credits = dict(counter_report.counts[UsageCounter.SANDBOX_COMPUTE_CREDITS])
    ai_token_credits = dict(counter_report.counts[UsageCounter.AI_CREDITS])
    # Absent from counter reports saved before the key existed.
    ai_compute_credits = dict(counter_report.counts.get("teams_with_ai_compute_credits_used_in_period", []))
    logs_bytes = dict(counter_report.counts[UsageCounter.LOGS_BYTES])
    mcp_event_counts = _timed_query(
        "mcp_event_count", get_teams_with_mcp_event_count_in_period, period.start, period.end
    )
    apm_tracing_bytes = convert_team_usage_rows_to_dict(
        _timed_query("apm_tracing_usage", get_teams_with_apm_tracing_usage_in_period, period.start, period.end)["bytes"]
    )

    # Clickhouse is good at counting things so we count across all teams rather than doing it one by one
    all_data: dict[str, dict[int, int]] = {
        "teams_with_event_count_in_period": dict(counter_report.counts[UsageCounter.EVENTS]),
        "teams_with_exceptions_captured_in_period": dict(counter_report.counts[UsageCounter.EXCEPTIONS]),
        "teams_with_recording_count_in_period": dict(counter_report.counts[UsageCounter.RECORDINGS]),
        "teams_with_rows_synced_in_period": dict(counter_report.counts[UsageCounter.ROWS_SYNCED]),
        "teams_with_decide_requests_count": dict(counter_report.counts[UsageCounter.FEATURE_FLAG_REQUESTS]),
        "teams_with_local_evaluation_requests_count": dict(
            counter_report.counts[UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_REQUESTS]
        ),
        "teams_with_local_evaluation_not_modified_requests_count": dict(
            counter_report.counts[UsageCounter.FEATURE_FLAG_LOCAL_EVALUATION_NOT_MODIFIED_REQUESTS]
        ),
        "teams_with_api_queries_read_bytes": convert_team_usage_rows_to_dict(api_queries_usage["read_bytes"]),
        "teams_with_cdp_trigger_events_metrics": dict(counter_report.counts[UsageCounter.CDP_INVOCATIONS]),
        "teams_with_rows_exported_in_period": dict(counter_report.counts[UsageCounter.ROWS_EXPORTED]),
        "teams_with_survey_responses_count_in_period": dict(counter_report.counts[UsageCounter.SURVEY_RESPONSES]),
        "teams_with_ai_event_count_in_period": dict(counter_report.counts[UsageCounter.AI_EVENTS]),
        "teams_with_mcp_event_count_in_period": convert_team_usage_rows_to_dict(mcp_event_counts),
        "teams_with_ai_credits_used_in_period": {
            team_id: combine_ai_credits(ai_token_credits.get(team_id, 0), ai_compute_credits.get(team_id, 0))
            for team_id in ai_token_credits.keys() | ai_compute_credits.keys()
        },
        "teams_with_signals_credits_used_in_period": dict(counter_report.counts[UsageCounter.SIGNALS_CREDITS]),
        "teams_with_signals_spend_credits_used_in_period": dict(
            counter_report.counts[UsageCounter.SIGNALS_SPEND_CREDITS]
        ),
        "teams_with_posthog_code_credits_used_in_period": {
            team_id: combine_posthog_code_credits(token_credits.get(team_id, 0), compute_credits.get(team_id, 0))
            for team_id in token_credits.keys() | compute_credits.keys()
        },
        "teams_with_posthog_code_token_credits_used_in_period": token_credits,
        "teams_with_sandbox_compute_credits_used_in_period": compute_credits,
        "teams_with_sandbox_compute_cpu_millicore_seconds_in_period": dict(
            counter_report.counts["teams_with_sandbox_compute_cpu_millicore_seconds_in_period"]
        ),
        "teams_with_sandbox_compute_memory_mib_seconds_in_period": dict(
            counter_report.counts["teams_with_sandbox_compute_memory_mib_seconds_in_period"]
        ),
        "teams_with_workflow_emails_sent_in_period": dict(counter_report.counts[UsageCounter.WORKFLOW_EMAILS]),
        "teams_with_workflow_push_sent_in_period": dict(counter_report.counts[UsageCounter.WORKFLOW_PUSH]),
        "teams_with_workflow_destinations_in_period": dict(counter_report.counts[UsageCounter.WORKFLOW_INVOCATIONS]),
        "teams_with_replay_vision_credits_used_in_period": dict(
            counter_report.counts[UsageCounter.REPLAY_VISION_CREDITS]
        ),
        # Logs and traces share one bucket, so a team that stays under the limit on each signal alone
        # but exceeds it combined has to be limited on both.
        "teams_with_logs_mb_in_period": {
            team_id: int((logs_bytes.get(team_id, 0) + apm_tracing_bytes.get(team_id, 0)) // 1_000_000)
            for team_id in logs_bytes.keys() | apm_tracing_bytes.keys()
        },
    }
    return _QuotaUsageCounts(by_team=all_data, offline_by_org=offline_usage)


class _FinishedYesterday:
    """
    Yesterday's finished quota counts, for the first quota run of each day.

    That run counts yesterday once as a finished day and writes the counts into `daily_usage`.
    A Redis key for the day then tells later runs to keep the stored counts instead of counting a whole
    day again. A run that skips or fails to write an organization leaves the key unset, so the next run counts
    yesterday again. Events for yesterday that arrive after a run sets the key count only when billing saves
    yesterday's report.
    """

    def __init__(self, service: UsageCounterService, *, today: DayRange) -> None:
        self._service = service
        self._range = get_previous_day(at=today.start)
        self._key = f"{YESTERDAY_FINISHED_KEY_PREFIX}{self._range.start.date().isoformat()}"
        self._redis = get_client()
        self._written: bool | None = None
        self._counts: _QuotaUsageCounts | None = None

    def for_organizations(
        self, teams: Sequence[Team], organizations: Sequence[Organization]
    ) -> dict[str, dict[str, int]] | None:
        """Returns None when an earlier run already wrote yesterday's finished counts."""
        if self._written is None:
            self._written = bool(self._redis.exists(self._key))
        if self._written:
            return None
        if self._counts is None:
            self._counts = _fetch_quota_usage_counts(self._service, self._range)
        reports = _aggregate_quota_usage(
            teams, self._counts.by_team, offline_usage=self._counts.offline_by_org, organizations=organizations
        )
        return {org_id: cast(dict[str, int], report) for org_id, report in reports.usage.items()}

    def finish(self) -> None:
        # A run that stops early leaves the day unmarked, so the next run counts yesterday again.
        if self._counts is not None:
            self._redis.set(self._key, 1, ex=YESTERDAY_FINISHED_TTL)


def _get_ai_overage_mb_by_team(service: UsageCounterService, period: DayRange) -> dict[int, int]:
    rows = service.get_legacy(UsageCounter.AI_OVERAGE_BYTES, period.start, period.end, caller="quota_limiting")
    return {team_id: int(overage_bytes // 1_000_000) for team_id, overage_bytes in rows}


def update_all_orgs_billing_quotas(
    dry_run: bool = False,
    progress_callback: Callable[[str, str, str], None] | None = None,
) -> QuotaLimitingRunResult:
    """Refresh organization quotas every 15 minutes, including today's usage."""
    total_start = time()
    period = get_current_day()
    service = UsageCounterService()

    tag_queries(product=Product.BILLING, feature=Feature.QUOTA_LIMITING)
    logger.info("quota_limiting_run", phase="queries", status="start")
    queries_start = time()
    todays_counts = _fetch_quota_usage_counts(service, period)
    all_data = todays_counts.by_team
    offline_usage = todays_counts.offline_by_org
    finished_yesterday = _FinishedYesterday(service, today=period)

    queries_duration_s = round((time() - queries_start), 1)
    logger.info(
        "quota_limiting_run",
        phase="queries",
        status="done",
        duration_ms=round(queries_duration_s * 1000, 1),
        query_count=len(all_data),
    )
    if progress_callback:
        progress_callback("queries_done", f"duration={queries_duration_s}s", f"query_count={len(all_data)}")

    teams_iterator = iter_billable_teams(
        team_fields=("id", "api_token"),
        organization_fields=(
            "id",
            "usage",
            "created_at",
            "never_drop_data",
            "customer_trust_scores",
            "customer_id",
            "is_active",
        ),
        buffer_teams=True,
    )
    total_orgs = (
        Team.objects.filter(is_demo=False, organization__for_internal_metrics=False)
        .values("organization_id")
        .distinct()
        .count()
    )
    quota_limited_orgs: dict[str, dict[str, int]] = {x.value: {} for x in QuotaResource}
    quota_limiting_suspended_orgs: dict[str, dict[str, int]] = {x.value: {} for x in QuotaResource}
    orgs_with_usage: dict[str, set[str]] = {x.value: set() for x in QuotaResource}
    quota_limited_teams: dict[str, dict[str, int]] = {x.value: {} for x in QuotaResource}
    quota_limiting_suspended_teams: dict[str, dict[str, int]] = {x.value: {} for x in QuotaResource}
    recordings_transitioned_team_ids: set[int] = set()
    recordings_field = QuotaResource.RECORDINGS.value
    failed_org_ids: set[str] = set()
    failed_team_tokens: set[str] = set()

    # Reconciliation must use this run's own snapshot, not the asynchronous 30-second cache.
    previously_quota_limited_team_tokens = {
        resource.value: list_shared_limited_team_attributes(
            resource, QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY, use_cache=False
        )
        for resource in QuotaResource
    }
    previously_quota_limiting_suspended_team_tokens = {
        resource.value: list_shared_limited_team_attributes(
            resource, QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY, use_cache=False
        )
        for resource in QuotaResource
    }
    store_snapshots = snapshot_quota_stores(
        {
            **{
                f"{QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value}{resource}": tokens
                for resource, tokens in previously_quota_limited_team_tokens.items()
            },
            **{
                f"{QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY.value}{resource}": tokens
                for resource, tokens in previously_quota_limiting_suspended_team_tokens.items()
            },
        }
    )
    previously_quota_limited_team_token_sets = {
        field: set(tokens) for field, tokens in previously_quota_limited_team_tokens.items()
    }
    redis_indicator_lookup = {
        field: tokens | set(previously_quota_limiting_suspended_team_tokens[field])
        for field, tokens in previously_quota_limited_team_token_sets.items()
    }
    previously_recordings_zset_tokens = _get_previous_recordings_zset_tokens()

    logger.info("quota_limiting_run", phase="org_loop", status="start", org_count=total_orgs)
    org_loop_start = time()
    orgs_processed = orgs_limited_count = orgs_suspended_count = refresh_count = candidate_count = orgs_skipped = 0
    refresh_total_seconds = candidates_total_seconds = 0.0

    def discard_decision(org_id: str, team_tokens: list[str]) -> None:
        failed_org_ids.add(org_id)
        failed_team_tokens.update(team_tokens)
        for resource in QuotaResource:
            quota_limited_orgs[resource.value].pop(org_id, None)
            quota_limiting_suspended_orgs[resource.value].pop(org_id, None)

    # The shared iterator keeps an organization's teams contiguous, including across read pages.
    organization_teams = _iter_quota_organizations(teams_iterator, offline_usage)
    for team_groups in batched(organization_teams, QUOTA_ORGANIZATION_BATCH_SIZE, strict=False):
        if not settings.TEST:
            close_old_connections()
        teams = [team for _, group in team_groups for team in group]
        reports = _aggregate_quota_usage(
            teams, all_data, offline_usage=offline_usage, organizations=[org for org, _ in team_groups]
        )
        orgs_by_id = reports.organizations
        teams_by_org = reports.team_tokens
        finished_yesterday_by_org = finished_yesterday.for_organizations(teams, list(orgs_by_id.values()))
        candidates_start = time()
        refresh_candidates = _identify_refresh_candidates(
            orgs_by_id,
            reports.usage,
            teams_by_org,
            previously_quota_limited_team_tokens,
            previously_quota_limiting_suspended_team_tokens,
            today=period.start.date(),
            finished_yesterday_by_org=finished_yesterday_by_org,
            redis_indicator_lookup=redis_indicator_lookup,
        )
        candidate_count += len(refresh_candidates)
        candidates_total_seconds += time() - candidates_start
        refresh_start = time()
        fresh_orgs = {
            str(org.id): org
            for org in retry_quota_database_operation(
                Organization.objects.filter(id__in=refresh_candidates)
                .only("id", "usage", "customer_trust_scores", "never_drop_data", "is_active")
                .annotate(usage_md5=MD5(Cast("usage", output_field=TextField())))
                .in_bulk
            ).values()
        }
        signals_recount_ids = [
            org_id
            for org_id, fresh in fresh_orgs.items()
            if (fresh.usage or {}).get(QuotaResource.SIGNALS_CREDITS.value)
        ]
        try:
            signals_recounts = retry_quota_database_operation(
                partial(get_self_driving_credits_used_in_period_for_orgs, signals_recount_ids, period.start, period.end)
            )
        except Exception as error:
            if isinstance(error, (DatabaseError, InterfaceError)) and not settings.TEST:
                close_old_connections()
            capture_exception(error, {"organization_ids": signals_recount_ids})
            # These organizations keep their existing limits. The loop still decides the rest of the chunk.
            for org_id in signals_recount_ids:
                discard_decision(org_id, teams_by_org.get(org_id, []))
            signals_recounts = {}
        refresh_count += len(fresh_orgs)
        refresh_total_seconds += time() - refresh_start
        usage_batch = QuotaUsageBatch()
        for org_id, todays_report in reports.usage.items():
            org = orgs_by_id[org_id]
            try:
                if org_id in failed_org_ids:
                    continue
                if (org.usage and org.usage.get("period")) or org.is_active is False:
                    if org_id in refresh_candidates:
                        fresh = fresh_orgs.get(org_id)
                        if fresh is None:
                            # Deletion cascades to the teams; drop their old quota entries during reconciliation.
                            continue
                        org.usage = fresh.usage
                        org.customer_trust_scores = fresh.customer_trust_scores
                        org.never_drop_data = fresh.never_drop_data
                        org.is_active = fresh.is_active
                        usage_batch.require_unchanged_usage(org, fresh.usage_md5)
                        if (org.usage or {}).get(QuotaResource.SIGNALS_CREDITS.value):
                            # Push refreshes can raise signals usage after the source snapshot. Recount before writing it.
                            todays_report["signals_credits"] = signals_recounts.get(org_id, 0)
                    _patch_todays_usage(
                        org,
                        todays_report,
                        today=period.start.date(),
                        finished_yesterday=(
                            None if finished_yesterday_by_org is None else finished_yesterday_by_org.get(org_id, {})
                        ),
                        batch=usage_batch,
                    )
                    org_is_limited = org_is_suspended = False
                    for resource in QuotaResource:
                        field = resource.value
                        result = org_quota_limited_until(
                            org,
                            resource,
                            previously_quota_limited_team_token_sets[field],
                            teams_by_org.get(org_id, []),
                            batch=usage_batch,
                        )
                        if result:
                            if _has_usage(org, resource):
                                orgs_with_usage[field].add(org_id)
                            quota_limited_until = result.get("quota_limited_until")
                            limiting_suspended_until = result.get("quota_limiting_suspended_until")
                            if limiting_suspended_until:
                                quota_limiting_suspended_orgs[field][org_id] = limiting_suspended_until
                                org_is_suspended = True
                            elif quota_limited_until:
                                quota_limited_orgs[field][org_id] = quota_limited_until
                                org_is_limited = True
                    orgs_limited_count += org_is_limited
                    orgs_suspended_count += org_is_suspended
            except Exception as error:
                if isinstance(error, (DatabaseError, InterfaceError)) and not settings.TEST:
                    close_old_connections()
                usage_batch.discard(org)
                discard_decision(org_id, teams_by_org.get(org_id, []))
                capture_exception(error, {"organization_id": org_id})
            finally:
                orgs_processed += 1

        # Do not reconcile Redis from decisions whose database writes failed.
        # A skipped organization's usage changed after this chunk read it, and that writer also updates Redis.
        for skipped_org_id in map(str, usage_batch.write()):
            orgs_limited_count -= any(skipped_org_id in orgs for orgs in quota_limited_orgs.values())
            orgs_suspended_count -= any(skipped_org_id in orgs for orgs in quota_limiting_suspended_orgs.values())
            orgs_skipped += 1
            discard_decision(skipped_org_id, teams_by_org.get(skipped_org_id, []))

        orgs_with_changes: set[str] = set()
        # Convert the org ids to team tokens
        for team in teams:
            team_was_in_recordings_zset = team.api_token in previously_recordings_zset_tokens
            if str(team.organization_id) in failed_org_ids:
                # Reconciliation still purges expired entries, and only a rebuild clears an expired recordings limit.
                if team_was_in_recordings_zset:
                    recordings_transitioned_team_ids.add(team.id)
                continue
            for field in quota_limited_orgs:
                org_id = str(team.organization.id)
                if org_id in quota_limited_orgs[field]:
                    quota_limited_teams[field][team.api_token] = quota_limited_orgs[field][org_id]

                    # If the team was not previously quota limited, we add it to the list of orgs that were added
                    if team.api_token not in previously_quota_limited_team_token_sets[field]:
                        orgs_with_changes.add(org_id)
                        if field == recordings_field and not team_was_in_recordings_zset:
                            recordings_transitioned_team_ids.add(team.id)
                elif org_id in quota_limiting_suspended_orgs[field]:
                    quota_limiting_suspended_teams[field][team.api_token] = quota_limiting_suspended_orgs[field][org_id]
                    if field == recordings_field and team_was_in_recordings_zset:
                        recordings_transitioned_team_ids.add(team.id)
                else:
                    # If the team was previously quota limited, we add it to the list of orgs that were removed
                    if team.api_token in previously_quota_limited_team_token_sets[field]:
                        orgs_with_changes.add(org_id)
                    # Decoupled from `orgs_with_changes` on purpose: the recordings RemoteConfig
                    # rebuild must also fire for tokens whose scores already expired naturally —
                    # those won't appear in the cached `previously_quota_limited_team_tokens` view,
                    # but they are still physically in the zset and the persisted config still
                    # carries `quotaLimited: ["recordings"]` until we rebuild.
                    if field == recordings_field and team_was_in_recordings_zset:
                        recordings_transitioned_team_ids.add(team.id)

        # Now we have the teams that are currently under quota limits
        # quota_limited_teams is a dict of resources to team tokens (e.g. {"events": {"phc_123": 1737867600}, "exceptions": {"phc_123": 1737867600}, "recordings": {"phc_123": 1737867600}, "rows_synced": {"phc_123": 1737867600}, "feature_flag_requests": {"phc_123": 1737867600}, "api_queries_read_bytes": {"phc_123": 1737867600}, "survey_responses": {"phc_123": 1737867600}})
        # quota_limiting_suspended_teams is a dict of resources to team tokens (e.g. {"events": {"phc_123": 1737867600}, "exceptions": {"phc_123": 1737867600}, "recordings": {"phc_123": 1737867600}, "rows_synced": {"phc_123": 1737867600}, "feature_flag_requests": {"phc_123": 1737867600}, "api_queries_read_bytes": {"phc_123": 1737867600}, "survey_responses": {"phc_123": 1737867600}})

        for org_id in orgs_with_changes:
            properties = {
                "quota_limited_events": quota_limited_orgs["events"].get(org_id, None),
                "quota_limited_exceptions": quota_limited_orgs["exceptions"].get(org_id, None),
                "quota_limited_recordings": quota_limited_orgs["recordings"].get(org_id, None),
                "quota_limited_rows_synced": quota_limited_orgs["rows_synced"].get(org_id, None),
                "quota_limited_feature_flags": quota_limited_orgs["feature_flag_requests"].get(org_id, None),
                "quota_limited_api_queries": quota_limited_orgs["api_queries_read_bytes"].get(org_id, None),
                "quota_limited_survey_responses": quota_limited_orgs["survey_responses"].get(org_id, None),
                "quota_limited_llm_events": quota_limited_orgs["llm_events"].get(org_id, None),
                "quota_limited_mcp_events": quota_limited_orgs["mcp_events"].get(org_id, None),
                "quota_limited_cdp_trigger_events": quota_limited_orgs["cdp_trigger_events"].get(org_id, None),
                "quota_limited_rows_exported": quota_limited_orgs["rows_exported"].get(org_id, None),
            }

            usage_batch.report_action(
                orgs_by_id[org_id],
                "organization quota limits changed",
                properties=properties,
                group_properties=properties,
            )

        usage_batch.publish()
        logger.info(
            "quota_limiting_run",
            phase="org_loop",
            status="progress",
            orgs_processed=orgs_processed,
            org_count=total_orgs,
            elapsed_ms=round((time() - org_loop_start) * 1000, 1),
        )
        if progress_callback:
            progress_callback(
                "org_processing",
                f"{orgs_processed}/{total_orgs}",
                f"limited={orgs_limited_count},suspended={orgs_suspended_count}",
            )

    # A skipped or failed organization still holds yesterday's partial count.
    if not failed_org_ids:
        finished_yesterday.finish()
    if not settings.TEST:
        close_old_connections()
    logger.info(
        "quota_limiting_run",
        phase="refresh_candidates",
        status="done",
        duration_ms=round(candidates_total_seconds * 1000, 1),
        candidate_count=candidate_count,
        org_count=orgs_processed,
    )
    logger.info(
        "quota_limiting_run",
        phase="org_loop",
        status="done",
        duration_ms=round((time() - org_loop_start) * 1000, 1),
        orgs_processed=orgs_processed,
        orgs_limited=orgs_limited_count,
        orgs_suspended=orgs_suspended_count,
        refresh_count=refresh_count,
        refresh_total_ms=round(refresh_total_seconds * 1000, 1),
        orgs_failed=len(failed_org_ids),
        orgs_skipped=orgs_skipped,
    )
    if progress_callback:
        progress_callback(
            "org_loop_done",
            f"{orgs_processed}/{total_orgs}",
            f"limited={orgs_limited_count},suspended={orgs_suspended_count}",
        )

    # A failed decision must not remove that organization's existing Redis state.
    if failed_team_tokens:
        store_snapshots = store_snapshots.without_tokens(failed_team_tokens)
        for field in previously_quota_limited_team_tokens:
            previously_quota_limited_team_tokens[field] = [
                token for token in previously_quota_limited_team_tokens[field] if token not in failed_team_tokens
            ]
            previously_quota_limiting_suspended_team_tokens[field] = [
                token
                for token in previously_quota_limiting_suspended_team_tokens[field]
                if token not in failed_team_tokens
            ]

    # Covers every team of a deactivated org, including demo projects and internal-metrics orgs that the run above skips.
    flag_limited_teams = quota_limited_teams[QuotaResource.FEATURE_FLAG_REQUESTS.value]
    for token in Team.objects.filter(organization__is_active=False).values_list("api_token", flat=True):
        flag_limited_teams.setdefault(token, _deactivated_org_flags_limited_until())

    if not dry_run:
        redis_start = time()
        for field in quota_limited_teams:
            reconcile_limited_team_tokens(
                QuotaResource(field),
                previously_quota_limited_team_tokens[field],
                quota_limited_teams[field],
                QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY,
                store_snapshots=store_snapshots,
            )
        for field in quota_limiting_suspended_teams:
            reconcile_limited_team_tokens(
                QuotaResource(field),
                previously_quota_limiting_suspended_team_tokens[field],
                quota_limiting_suspended_teams[field],
                QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY,
                store_snapshots=store_snapshots,
            )
        # Re-project every team limited before or after this run: the blob TTL is the limit's end,
        # which can move for a team that stays limited.
        changed_ai_tokens: set[str] = set()
        for resource in (QuotaResource.AI_CREDITS, QuotaResource.POSTHOG_CODE_CREDITS):
            changed_ai_tokens |= set(previously_quota_limited_team_tokens[resource.value]) | set(
                quota_limited_teams[resource.value]
            )
        if changed_ai_tokens:
            _project_llm_gateway_quota_for_tokens(changed_ai_tokens)
        redis_duration_s = round((time() - redis_start), 1)
        logger.info("quota_limiting_run", phase="redis", status="done", duration_ms=round(redis_duration_s * 1000, 1))
        if progress_callback:
            progress_callback("redis_done", f"duration={redis_duration_s}s", "")

        if recordings_transitioned_team_ids:
            dispatch_recordings_remote_config_sync(recordings_transitioned_team_ids)

        # The optional store goes last so a slow copy cannot delay any authoritative step.
        reconcile_secondary_quota_sets(
            store_snapshots,
            {
                **{
                    f"{QuotaLimitingCaches.QUOTA_LIMITER_CACHE_KEY.value}{field}": tokens
                    for field, tokens in quota_limited_teams.items()
                },
                **{
                    f"{QuotaLimitingCaches.QUOTA_LIMITING_SUSPENDED_KEY.value}{field}": tokens
                    for field, tokens in quota_limiting_suspended_teams.items()
                },
            },
        )

    # No quota reads AI overage yet, so it runs after every decision is written and cannot delay them.
    ai_overage_mb = _timed_query("ai_overage_mb", _get_ai_overage_mb_by_team, service, period)

    total_duration_s = time() - total_start
    logger.info(
        "quota_limiting_run",
        phase="total",
        status="done",
        duration_ms=round(total_duration_s * 1000, 1),
        orgs_processed=orgs_processed,
        orgs_limited=orgs_limited_count,
        orgs_suspended=orgs_suspended_count,
    )

    return QuotaLimitingRunResult(
        quota_limited_orgs=quota_limited_orgs,
        quota_limiting_suspended_orgs=quota_limiting_suspended_orgs,
        orgs_with_usage=orgs_with_usage,
        discarded_orgs=failed_org_ids,
        stats={
            "duration_s": round(total_duration_s, 1),
            "orgs_total": total_orgs,
            "orgs_processed": orgs_processed,
            "orgs_limited": orgs_limited_count,
            "orgs_suspended": orgs_suspended_count,
            "ai_overage_teams": len(ai_overage_mb),
            "ai_overage_mb": sum(ai_overage_mb.values()),
        },
    )


# -------------------------------------------------------------------------------------------------
# HELPER FUNCTIONS
# -------------------------------------------------------------------------------------------------


def get_team_attribute_by_quota_resource(organization: Organization) -> list[str]:
    team_tokens: list[str] = [x for x in list(organization.teams.values_list("api_token", flat=True)) if x]

    if not team_tokens:
        capture_exception(
            Exception(f"quota_limiting: No team tokens found for organization"), {"organization_id": organization.id}
        )

    return team_tokens


def update_organization_usage_field(organization: Organization, resource: QuotaResource, key: str, value: Any) -> None:
    """
    Helper function to safely update a field within organization.usage[resource][key]
    If value is None, the key will be deleted.

    Note: For updating multiple fields at once, use update_organization_usage_fields instead
    to reduce database calls.
    """
    update_organization_usage_fields(organization, resource, {key: value})


def update_organization_usage_fields(
    organization: Organization, resource: QuotaResource, fields: dict[str, Any], *, batch: QuotaUsageBatch | None = None
) -> None:
    """
    Patches specific keys inside organization.usage[resource] using a partial-write
    SQL UPDATE so concurrent billing-owned fields (`usage`, `limit`, `period`) are not
    clobbered by stale snapshots loaded earlier in the cron run.

    `None` deletes the key, anything else sets it. Mirrors the in-memory state on
    `organization` so subsequent reads in the same cron iteration see the new values.
    Matches the prior `save(update_fields=["usage"])` behavior of leaving `updated_at`
    untouched. The raw-SQL UPDATE also bypasses Django model signals, so this
    intentionally does not emit an `Organization` activity-log entry.
    """
    if not fields:
        return
    if not organization.usage:
        capture_exception(
            Exception("quota_limiting: No usage found for organization"), {"organization_id": organization.id}
        )
        return
    if resource.value not in organization.usage:
        capture_exception(
            Exception("quota_limiting: No usage found for resource for organization"),
            {"organization_id": organization.id, "resource": resource.value},
        )
        return

    for key, value in fields.items():
        if value is None:
            organization.usage[resource.value].pop(key, None)
        else:
            organization.usage[resource.value][key] = value

    _patch_organization_usage_jsonb(
        organization,
        [([resource.value, key], value) for key, value in fields.items()],
        batch=batch,
    )
