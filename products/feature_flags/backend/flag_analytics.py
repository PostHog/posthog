import time
from datetime import datetime
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q

import structlog

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.materialized_columns import get_materialized_column_for_property
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.constants import FlagRequestType
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.models.event.new_events_schema import flag_evaluations_read_table, use_new_events_schema
from posthog.redis import get_client, redis
from posthog.usage_ingestion.client import UsageRecord, report_usage

from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.facade.flags import get_flag_evaluations_read_config
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.feature_flags.backend.usage_dashboard import add_enriched_insights_to_feature_flag_dashboard

if TYPE_CHECKING:
    from posthoganalytics import Posthog

logger = structlog.get_logger(__name__)

REDIS_LOCK_TOKEN = "posthog:decide_analytics:lock"
CACHE_BUCKET_SIZE = 60 * 2  # duration in seconds
TEAM_KEY_CHECK_BATCH_SIZE = 1000

# Per-team counts of the local evaluation requests that Django served, held until the next usage report.
# The legacy local evaluation counter also holds requests that the Rust definitions service counted
# and reported itself, so reporting from that counter would count those requests twice.
DJANGO_LOCAL_EVALUATION_USAGE_KEY = "posthog:django_local_evaluation_usage"
# usage-ingestion rejects a request with more records than USAGE_INGESTION_MAX_BATCH_SIZE, which defaults to 500.
USAGE_RECORDS_PER_REQUEST = 500

# SDK library names must match the Rust Library::as_str() values in
# rust/feature-flags/src/handler/types.rs
SDK_LIBRARIES = [
    "posthog-js",
    "posthog-node",
    "posthog-node-mcp",
    "posthog-edge",
    "posthog-convex",
    "posthog-python",
    "posthog-python-mcp",
    "posthog-rs-mcp",
    "posthog-go-mcp",
    "posthog-ruby-mcp",
    "posthog-php",
    "posthog-laravel",
    "posthog-ruby",
    "posthog-rails",
    "posthog-go",
    "posthog-java",
    "posthog-dotnet",
    "posthog-aspnetcore",
    "posthog-elixir",
    "posthog-rs",
    "posthog-android",
    "posthog-ios",
    "posthog-react-native",
    "posthog-flutter",
    "posthog-kmp",
    "posthog-unity",
    "posthog-godot",
    "posthog-unreal",
    "posthog-electron",
    "posthog-server",
    "other",
]

# :NOTE: When making changes here, make sure you run test_no_interference_between_different_types_of_new_incoming_increments
# locally. It's not included in CI because of tricky patching freeze time in thread issues.


# Remote config requests are tracked for telemetry only; billing consumes the decide and
# local evaluation events (see usage_report.py), so the remote config event never bills.
# Local evaluation 304s get their own counter because they bill at the decide rate.
_REQUEST_BUCKET_PREFIXES = {
    FlagRequestType.DECIDE: "decide_requests",
    FlagRequestType.LOCAL_EVALUATION: "local_evaluation_requests",
    FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED: "local_evaluation_not_modified_requests",
    FlagRequestType.REMOTE_CONFIG: "remote_config_requests",
}

EXPORTED_REQUEST_TYPES = (
    FlagRequestType.DECIDE,
    FlagRequestType.LOCAL_EVALUATION,
    FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED,
    FlagRequestType.REMOTE_CONFIG,
)

USAGE_EVENT_NAMES = {
    FlagRequestType.DECIDE: "decide usage",
    FlagRequestType.LOCAL_EVALUATION: "local evaluation usage",
    FlagRequestType.LOCAL_EVALUATION_NOT_MODIFIED: "local evaluation not modified usage",
    FlagRequestType.REMOTE_CONFIG: "remote config usage",
}

# A full local evaluation response costs ten decide requests. A 304 costs one, because it
# sends no definitions.
LOCAL_EVALUATION_BILLING_WEIGHT = 10


def billable_feature_flag_requests(*, decide: int, local_evaluation: int, local_evaluation_not_modified: int) -> int:
    return decide + local_evaluation * LOCAL_EVALUATION_BILLING_WEIGHT + local_evaluation_not_modified


def _request_bucket_prefix(request_type: FlagRequestType) -> str:
    try:
        return _REQUEST_BUCKET_PREFIXES[request_type]
    except KeyError:
        raise ValueError(f"Unknown request type: {request_type}") from None


def get_team_request_key(team_id: int, request_type: FlagRequestType) -> str:
    return f"posthog:{_request_bucket_prefix(request_type)}:{team_id}"


def get_team_request_library_key(team_id: int, request_type: FlagRequestType, library: str) -> str:
    """Get the Redis key for SDK-specific request counts."""
    return f"posthog:{_request_bucket_prefix(request_type)}:sdk:{team_id}:{library}"


def increment_request_count(
    team_id: int, count: int = 1, request_type: FlagRequestType = FlagRequestType.DECIDE
) -> None:
    if not settings.FLAGS_BILLING_COUNTERS_ENABLED:
        return
    try:
        client = get_client()
        time_bucket = str(int(time.time() / CACHE_BUCKET_SIZE))
        key_name = get_team_request_key(team_id, request_type)
        client.hincrby(key_name, time_bucket, count)
    except Exception as error:
        capture_exception(error)


def increment_local_evaluation_request_counts(team_id: int) -> None:
    if not settings.FLAGS_BILLING_COUNTERS_ENABLED:
        return
    # One round trip for both counters, so a Redis stall delays the flag list request once.
    try:
        pipe = get_client().pipeline(transaction=False)
        pipe.hincrby(
            get_team_request_key(team_id, FlagRequestType.LOCAL_EVALUATION),
            str(int(time.time() / CACHE_BUCKET_SIZE)),
            1,
        )
        pipe.hincrby(DJANGO_LOCAL_EVALUATION_USAGE_KEY, str(team_id), 1)
        pipe.execute()
    except Exception as error:
        capture_exception(error)


def report_django_local_evaluation_usage() -> None:
    # One transaction reads and clears the counts, so a request counted after it waits for the next report.
    pipe = get_client().pipeline(transaction=True)
    pipe.hgetall(DJANGO_LOCAL_EVALUATION_USAGE_KEY)
    pipe.delete(DJANGO_LOCAL_EVALUATION_USAGE_KEY)
    counts, _ = pipe.execute()
    records = [
        UsageRecord(
            record_id=str(uuid4()),
            producer_id="feature-flags-django",
            team_id=int(team_id),
            usage_key="feature_flag_local_evaluation_requests",
            unit="requests",
            quantity=int(count),
        )
        for team_id, count in counts.items()
    ]
    for chunk in batched(records, USAGE_RECORDS_PER_REQUEST, strict=False):
        report_usage(chunk, site="django_flag_definitions")


def _extract_total_count_for_key_from_redis_hash(client: redis.Redis, key: str) -> tuple[int, int, int]:
    total_count = 0
    existing_values = client.hgetall(key)
    time_buckets = existing_values.keys()
    min_time = int(time.time())
    max_time = 0
    # The latest bucket is still being filled, so we don't want to delete it nor count it.
    # It will be counted in a later iteration, when it's not being filled anymore.
    if time_buckets and len(time_buckets) > 1:
        # redis returns encoded bytes, so we need to convert them into unix epoch for sorting
        for time_bucket in sorted(time_buckets, key=lambda bucket: int(bucket))[:-1]:
            min_time = min(min_time, int(time_bucket) * CACHE_BUCKET_SIZE)
            max_time = max(max_time, int(time_bucket) * CACHE_BUCKET_SIZE)
            total_count += int(existing_values[time_bucket])
            client.hdel(key, time_bucket)

    return total_count, min_time, max_time


def _extract_sdk_breakdown_from_redis(
    client: redis.Redis, team_id: int, request_type: FlagRequestType
) -> dict[str, int]:
    """
    Extract per-SDK request counts from Redis, consuming the buckets.
    Returns a dict mapping SDK name to total count.

    Uses Redis pipelining to fetch all SDK keys in a single round-trip,
    then deletes consumed buckets in another round-trip.
    """
    # Build all keys upfront
    keys = [get_team_request_library_key(team_id, request_type, library) for library in SDK_LIBRARIES]

    # Pipeline HGETALL for all SDK keys in one round-trip
    pipe = client.pipeline(transaction=False)
    for key in keys:
        pipe.hgetall(key)
    results = pipe.execute()

    # Process results and collect buckets to delete
    sdk_breakdown: dict[str, int] = {}
    deletions: list[tuple[str, list[bytes]]] = []

    for library, key, existing_values in zip(SDK_LIBRARIES, keys, results):
        if not existing_values:
            continue

        time_buckets = existing_values.keys()
        # The latest bucket is still being filled, so we don't want to delete it nor count it.
        # It will be counted in a later iteration, when it's not being filled anymore.
        if len(time_buckets) <= 1:
            continue

        total_count = 0
        buckets_to_delete: list[bytes] = []

        # Sort buckets and skip the latest one (still being filled)
        for time_bucket in sorted(time_buckets, key=lambda bucket: int(bucket))[:-1]:
            total_count += int(existing_values[time_bucket])
            buckets_to_delete.append(time_bucket)

        if total_count > 0:
            sdk_breakdown[library] = total_count
            deletions.append((key, buckets_to_delete))

    # Pipeline all deletions in one round-trip
    if deletions:
        pipe = client.pipeline(transaction=False)
        for key, buckets in deletions:
            for bucket in buckets:
                pipe.hdel(key, bucket)
        pipe.execute()

    return sdk_breakdown


def capture_usage_for_all_teams(ph_client: "Posthog") -> None:
    client = get_client()
    teams = Team.objects.exclude(Q(organization__for_internal_metrics=True) | Q(is_demo=True)).only("id", "uuid")
    # Most teams have no flag requests, so one pipelined key check per batch skips them in bulk.
    for batch in batched(teams, TEAM_KEY_CHECK_BATCH_SIZE, strict=False):
        pipe = client.pipeline(transaction=False)
        for team in batch:
            pipe.exists(*(get_team_request_key(team.id, request_type) for request_type in EXPORTED_REQUEST_TYPES))
        try:
            key_counts = pipe.execute()
        except redis.exceptions.RedisError as error:
            # Export the whole batch so that one failed check does not stop the pass.
            # The per-team export catches its own Redis errors.
            capture_exception(error)
            key_counts = [len(EXPORTED_REQUEST_TYPES)] * len(batch)
        for team, existing_keys in zip(batch, key_counts):
            if existing_keys:
                capture_team_decide_usage(ph_client, team.id, team.uuid)


def _capture_team_usage_for_request_type(
    ph_client: "Posthog",
    client: redis.Redis,
    team_id: int,
    team_uuid: str,
    request_type: FlagRequestType,
    billing_token: str | None,
) -> None:
    key_name = get_team_request_key(team_id, request_type)
    total_count, min_time, max_time = _extract_total_count_for_key_from_redis_hash(client, key_name)
    sdk_breakdown = _extract_sdk_breakdown_from_redis(client, team_id, request_type)

    if total_count == 0 or not billing_token:
        return

    properties: dict = {
        "count": total_count,
        "team_id": team_id,
        "team_uuid": team_uuid,
        "min_time": min_time,
        "max_time": max_time,
        "token": billing_token,
    }
    if sdk_breakdown:
        properties["sdk_breakdown"] = sdk_breakdown

    ph_client.capture(
        distinct_id=team_id,
        event=USAGE_EVENT_NAMES[request_type],
        properties=properties,
    )


def capture_team_decide_usage(ph_client: "Posthog", team_id: int, team_uuid: str) -> None:
    try:
        client = get_client()

        with client.lock(f"{REDIS_LOCK_TOKEN}:{team_id}", timeout=60, blocking=False):
            billing_token = settings.DECIDE_BILLING_ANALYTICS_TOKEN
            for request_type in EXPORTED_REQUEST_TYPES:
                _capture_team_usage_for_request_type(ph_client, client, team_id, team_uuid, request_type, billing_token)

    except redis.exceptions.LockError:
        # lock wasn't acquired, which means another worker is working on this, so we don't need to do anything
        pass
    except Exception as error:
        capture_exception(error)


def _enriched_flag_key_expr_sql() -> str:
    """SQL expression for the `feature_flag` property, using the materialized column when available.

    This query spans all teams so it can't go through the HogQL printer; the
    materialized-column lookup has to be done by hand, with a JSONExtractString
    fallback for instances where the property isn't materialized. Nullable
    columns are coalesced to '' to match JSONExtractString's missing-property
    behavior.
    """
    column = get_materialized_column_for_property("events", "properties", "feature_flag")
    if column is None:
        return "JSONExtractString(properties, 'feature_flag')"
    if column.is_nullable:
        return f"ifNull(`{column.name}`, '')"
    return f"`{column.name}`"


def _build_enriched_analytics_query() -> str:
    return f"""
        SELECT team_id, {_enriched_flag_key_expr_sql()} as flag_key
        FROM events
        PREWHERE event IN ('$feature_view', '$feature_interaction')
        AND timestamp between %(begin)s AND %(end)s
        GROUP BY team_id, flag_key
    """


def find_flags_with_enriched_analytics(begin: datetime, end: datetime):
    tag_queries(product=Product.FEATURE_FLAGS, feature=Feature.ENRICHMENT, name="find_flags_with_enriched_analytics")
    result = sync_execute(_build_enriched_analytics_query(), {"begin": begin, "end": end})

    for row in result:
        if not isinstance(row, tuple | list) or len(row) < 2:
            logger.warning(
                "find_flags_with_enriched_analytics_malformed_row",
                row_type=type(row).__name__,
                row_length=len(row) if isinstance(row, tuple | list) else None,
            )
            continue

        team_id, flag_key = row[0], row[1]
        try:
            team = Team.objects.only("project_id").get(id=team_id)
            flag = FeatureFlag.objects.get(team__project_id=team.project_id, key=flag_key)
            if not flag.has_enriched_analytics:
                # A failed enrichment rolls back the flag update, so the next run retries this
                # flag instead of skipping it as already enriched.
                with transaction.atomic():
                    flag.has_enriched_analytics = True
                    flag.save()
                    if flag.usage_dashboard_id and not flag.usage_dashboard_has_enriched_insights:
                        add_enriched_insights_to_feature_flag_dashboard(flag, flag.usage_dashboard_id)
        except (Team.DoesNotExist, FeatureFlag.DoesNotExist):
            pass
        except Exception as e:
            capture_exception(e)


# Cross-project evaluation counts (used by the organization feature-flag projects grid)

CROSS_PROJECT_EVALS_CACHE_TTL = 300


def _flag_key_filter_sql() -> str:
    """SQL for matching the `$feature_flag` property, using the materialized column when available.

    Falls back to JSONExtractString so the query still works when the property
    isn't materialized on this ClickHouse instance.
    """
    column = get_materialized_column_for_property("events", "properties", "$feature_flag")
    if column is not None:
        # No ifNull for nullable columns: NULL never equals a real flag key,
        # matching the JSONExtractString('') behavior, and the bare column
        # keeps any skip index usable.
        return f"`{column.name}` = %(flag_key)s"
    return "JSONExtractString(properties, '$feature_flag') = %(flag_key)s"


def _source_tables_by_team(team_ids: list[int], *, from_flag_evaluations: bool) -> dict[int, str]:
    """The table that each team's flag calls are read from. A team's flag-calls table follows its events table."""
    if not from_flag_evaluations:
        return dict.fromkeys(team_ids, "events")
    return {team_id: flag_evaluations_read_table(use_new_events_schema(team_id)) for team_id in team_ids}


def _build_cross_project_evals_query(table: str, team_ids_param: str) -> str:
    if table != "events":
        # The flag-calls tables store only $feature_flag_called rows, so they need no event filter.
        prewhere, flag_key_filter = "", "flag_key = %(flag_key)s"
    else:
        prewhere, flag_key_filter = "PREWHERE event = '$feature_flag_called'", _flag_key_filter_sql()
    return f"""
SELECT team_id, count() AS evaluations
FROM {table}
{prewhere}
WHERE {flag_key_filter}
  AND team_id IN %({team_ids_param})s
  AND timestamp >= now() - INTERVAL 7 DAY
GROUP BY team_id
"""


def _count_evaluations_7d_by_team(flag_key: str, tables: dict[int, str]) -> dict[int, int] | None:
    tag_queries(product=Product.FEATURE_FLAGS, feature=Feature.QUERY, name="get_evaluations_7d_by_team")
    team_ids_by_table = {
        table: tuple(team_id for team_id, name in tables.items() if name == table)
        for table in sorted(set(tables.values()))
    }
    params = {f"team_ids_{index}": team_ids for index, team_ids in enumerate(team_ids_by_table.values())}
    try:
        # One query reads every source table, so every team's window starts at the same now().
        query = "UNION ALL".join(
            _build_cross_project_evals_query(table, f"team_ids_{index}")
            for index, table in enumerate(team_ids_by_table)
        )
        rows = sync_execute(query, {"flag_key": flag_key, **params})
    except Exception as error:
        capture_exception(error)
        return None

    counts = dict.fromkeys(tables, 0)
    for team_id, evaluations in rows:
        counts[int(team_id)] = int(evaluations)
    return counts


def get_evaluations_7d_by_team(
    flag_key: str, team_ids: list[int], *, from_flag_evaluations: bool
) -> dict[int, int] | None:
    """Return per-team 7-day counts of `$feature_flag_called` events for flag_key.

    Reads flag_evaluations when `from_flag_evaluations` is set, and events otherwise. A team that reads the native
    JSON events table reads flag_evaluations_json instead of flag_evaluations while FLAG_EVALUATIONS_READS_JSON is on.
    Returns a dict mapping team_id -> count (all requested team ids are present;
    teams with no events map to 0). Returns `None` when ClickHouse fails so the
    caller can render an unavailable state instead of a misleading zero.
    """
    if not team_ids:
        return {}
    return _count_evaluations_7d_by_team(
        flag_key, _source_tables_by_team(team_ids, from_flag_evaluations=from_flag_evaluations)
    )


def get_cached_evaluations_7d_by_team(
    flag_key: str, team_ids: list[int], organization_id: UUID
) -> dict[int, int] | None:
    """Cached variant of get_evaluations_7d_by_team with a 5-minute TTL.

    Every team in `team_ids` must belong to the organization `organization_id`.
    Failure results (None) are not cached, so recovery is immediate once
    ClickHouse is reachable again.
    """
    if not team_ids:
        return {}

    from_flag_evaluations = (
        get_flag_evaluations_read_config(organization_id, team_id=team_ids[0]).mode != FlagEvaluationsMode.EVENTS
    )
    # The key names each team's source table, so a mode or switch change cannot serve a count read from another table.
    tables = _source_tables_by_team(team_ids, from_flag_evaluations=from_flag_evaluations)
    cache_key = f"flag_analytics:evals_7d:{flag_key}:" + ",".join(f"{t}={tables[t]}" for t in sorted(tables))
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    result = _count_evaluations_7d_by_team(flag_key, tables)
    if result is not None:
        cache.set(cache_key, result, timeout=CROSS_PROJECT_EVALS_CACHE_TTL)
    return result
