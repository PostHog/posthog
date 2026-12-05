"""
Batch management operations for HyperCache-backed team caches.

This module provides unified batch operations for managing team-indexed HyperCaches
(flags, team metadata, etc.). Each cache type can define a HyperCacheManagementConfig
that specifies how to perform batch operations.

Operations include:
- Warming all caches with configurable batching and TTL staggering
- Gathering cache statistics and coverage metrics
"""

import random
import statistics
from collections.abc import Callable, Iterable
from itertools import batched
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from django.db.models import QuerySet

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connection

import structlog
from posthoganalytics import capture_exception
from prometheus_client import Counter, Gauge

from posthog.dataclasses import frozen
from posthog.metrics import pushed_metrics_registry
from posthog.models.team.team import Team
from posthog.models.utils import mask_key_value
from posthog.redis import get_client
from posthog.storage.hypercache import HyperCache

logger = structlog.get_logger(__name__)


# Configuration constants for cache operations
# These affect performance vs resource usage tradeoffs

# Pipeline batch size for Redis operations
# Balance between network round trips (smaller = more trips) and memory (larger = more memory)
# 5000 chosen to match team processing batch size and minimize network overhead
# With 200K teams, this means ~40 round trips
REDIS_PIPELINE_BATCH_SIZE = 5000

# Sample size for cache size analysis
# Smaller = faster but less accurate, larger = slower but more representative
# 1000 chosen for ~3% margin of error (vs ~10% with n=100) on 200K team population
# Adds ~2-3 seconds vs 100, but provides much better accuracy for operational analysis
CACHE_SIZE_SAMPLE_LIMIT = 1000


# Consolidated HyperCache metrics with namespace labels
# These replace cache-specific metrics in flags_cache.py and team_metadata_cache.py
# Note: Batch refresh duration is tracked by the generic posthog_celery_task_duration_seconds metric

HYPERCACHE_SIGNAL_UPDATE_COUNTER = Counter(
    "posthog_hypercache_signal_updates",
    "Cache updates triggered by Django signals",
    labelnames=["namespace", "cache_name", "operation", "result"],
)


def push_hypercache_stats_metrics(
    namespace: str,
    cache_name: str,
    coverage_percent: float,
    entries_total: int,
    expiry_tracked_total: int,
    size_bytes: int | None,
) -> None:
    """
    Push HyperCache stats metrics to Pushgateway for single-value display.

    Gauge metrics are pushed to Pushgateway instead of using module-level gauges
    to ensure only one value per metric appears in Grafana dashboards.

    Multiple caches can share a namespace (e.g. the team_metadata cache and the
    llm_gateway_policy cache both live under namespace="team_metadata"), so
    metrics are labeled and grouped by cache_name as well — otherwise the two
    caches collide on a single {namespace} series and overwrite each other's
    coverage/size values.

    Args:
        namespace: The HyperCache namespace (e.g., "feature_flags", "team_metadata")
        cache_name: The canonical cache name (e.g., "team_metadata", "llm_gateway_policy")
        coverage_percent: Percentage of teams with cached data
        entries_total: Total number of entries in the HyperCache
        expiry_tracked_total: Number of entries tracked in the expiry sorted set
        size_bytes: Estimated total cache size in bytes (None if unknown)
    """
    if not settings.PROM_PUSHGATEWAY_ADDRESS:
        return

    # (namespace, cache_name) must be unique per cache — caches sharing a namespace
    # rely on cache_name to keep their series and Pushgateway groups distinct.
    gauges = [
        ("posthog_hypercache_coverage_percent", "Percentage of teams with cached data", coverage_percent),
        ("posthog_hypercache_entries_total", "Total number of entries in the HyperCache", entries_total),
        (
            "posthog_hypercache_expiry_tracked_total",
            "Number of entries tracked in the expiry sorted set",
            expiry_tracked_total,
        ),
        ("posthog_hypercache_size_bytes", "Estimated total cache size in bytes", size_bytes),
    ]

    try:
        with pushed_metrics_registry(f"hypercache_stats_{namespace}_{cache_name}") as registry:
            for name, description, value in gauges:
                if value is None:
                    continue
                gauge = Gauge(name, description, labelnames=["namespace", "cache_name"], registry=registry)
                gauge.labels(namespace=namespace, cache_name=cache_name).set(value)
    except Exception as e:
        logger.warning(
            "Failed to push hypercache stats to Pushgateway",
            error=str(e),
            namespace=namespace,
            cache_name=cache_name,
        )


def push_hypercache_teams_processed_metrics(
    namespace: str,
    cache_name: str,
    successful: int,
    failed: int,
    enqueued: int = 0,
    expiry_backlog: int | None = None,
    expiry_backlog_before: int | None = None,
    oldest_expiry_seconds: float | None = None,
    limit_reached: bool | None = None,
) -> None:
    """
    Push teams processed metrics to Pushgateway after batch refresh operations.

    Uses Gauges instead of Counters because Counters don't work well with PushGateway
    (they reset on each push). Gauges show the count from the most recent batch run,
    which is the relevant information for an hourly task.

    Labeled and grouped by cache_name in addition to namespace so caches sharing a
    namespace don't overwrite each other's series (see push_hypercache_stats_metrics).

    Args:
        namespace: The HyperCache namespace (e.g., "feature_flags", "team_metadata")
        cache_name: The canonical cache name (e.g., "team_metadata", "llm_gateway_policy")
        successful: Number of teams successfully processed
        failed: Number of teams that failed processing
        enqueued: Number of teams whose refresh was routed to another builder instead
            of being built in this process. Kept apart from `successful` because the
            build has not happened yet when the run ends, so folding the two together
            would report a healthy sweep while the other builder was down.
        expiry_backlog: Entries in the expiry sorted set that are due for refresh,
            sampled after the run. None when the count is unavailable, which pushes
            no series rather than a zero that reads as a drained queue.
        expiry_backlog_before: The same count, sampled before the run started. See
            `RefreshRun` in `cache_expiry_manager` for why the before sample is the
            one to trust.
        oldest_expiry_seconds: Seconds until the oldest tracked entry expires, sampled
            before the run started. Negative once that entry is past its expiry.
        limit_reached: Whether the run took as many teams as its limit allowed. Read
            from the sorted-set range, which is capped at the limit, so a run that
            drained the queue exactly also reports True. `expiry_backlog_before` is
            the unbounded count and settles that case. None when the caller cannot
            tell, which pushes no series.

    Every optional value is dropped when None. The push is a PUT that replaces the whole
    job, so a dropped series disappears from Pushgateway rather than holding its previous
    reading. The gap is the signal: it says Redis did not answer, where a zero would say
    the queue is drained. Alert on absence, not on a stale value.
    """
    if not settings.PROM_PUSHGATEWAY_ADDRESS:
        return

    run_gauges = [
        (
            "posthog_hypercache_expiry_backlog_last_run",
            "Entries due for refresh in the expiry sorted set, sampled after the last batch refresh run",
            expiry_backlog,
        ),
        (
            "posthog_hypercache_expiry_backlog_before_run",
            "Entries due for refresh in the expiry sorted set, sampled before the last batch refresh run started",
            expiry_backlog_before,
        ),
        (
            "posthog_hypercache_expiry_oldest_before_run_seconds",
            "Seconds until the oldest tracked entry expires, sampled before the last batch refresh run started, negative once it is past expiry",
            oldest_expiry_seconds,
        ),
        (
            "posthog_hypercache_refresh_limit_reached_last_run",
            "1 when the last batch refresh run took as many teams as its limit allowed, 0 otherwise",
            None if limit_reached is None else int(limit_reached),
        ),
    ]

    try:
        with pushed_metrics_registry(f"hypercache_teams_processed_{namespace}_{cache_name}") as registry:
            success_gauge = Gauge(
                "posthog_hypercache_teams_processed_last_run",
                "Teams processed in the last batch refresh run",
                labelnames=["namespace", "cache_name", "result"],
                registry=registry,
            )
            success_gauge.labels(namespace=namespace, cache_name=cache_name, result="success").set(successful)
            success_gauge.labels(namespace=namespace, cache_name=cache_name, result="failure").set(failed)
            success_gauge.labels(namespace=namespace, cache_name=cache_name, result="enqueued").set(enqueued)

            for name, description, value in run_gauges:
                if value is None:
                    continue
                gauge = Gauge(name, description, labelnames=["namespace", "cache_name"], registry=registry)
                gauge.labels(namespace=namespace, cache_name=cache_name).set(value)
    except Exception as e:
        logger.warning(
            "Failed to push hypercache teams processed to Pushgateway",
            error=str(e),
            namespace=namespace,
            cache_name=cache_name,
        )


class UpdateFn(Protocol):
    """Protocol for cache update functions that accept team and optional TTL."""

    def __call__(self, team: Team | int, ttl: int | None = None) -> bool: ...


@frozen
class HyperCacheManagementConfig:
    """
    Configuration for batch HyperCache management operations.

    Each HyperCache (flags, team metadata, etc.) should define one of these
    configs to specify how batch operations should work.

    Most properties are derived from conventions to reduce boilerplate.
    Only 3 properties need to be specified explicitly.

    Metrics are now consolidated and use namespace labels instead of per-cache counters.
    """

    # Required properties
    hypercache: HyperCache  # HyperCache instance
    update_fn: UpdateFn  # Function to update cache for a team
    cache_name: str  # Canonical cache name (e.g., "flags", "team_metadata")

    # Optional queryset function to scope which teams are processed during
    # verification and management commands. When set, only teams returned by
    # this queryset are iterated. Teams outside the queryset are skipped entirely.
    get_teams_queryset_fn: Callable[[], "QuerySet"] | None = None

    # Optional batch function to determine which teams should skip fixes.
    # Used to implement grace periods for recently updated data, avoiding race
    # conditions between async cache updates and verification.
    # Takes a list of team IDs, returns a set of team IDs that should skip fixes.
    # Called once per batch for efficiency (avoids N+1 queries).
    get_team_ids_to_skip_fix_fn: Callable[[list[int]], set[int]] | None = None

    # When True, a full cache_miss is repaired even for a team in the grace period.
    # Only set for caches with no read-through DB fallback, where a miss is a hard
    # user-facing failure (the Rust /flags/definitions endpoint 503s). Read-through
    # caches (flags, team_metadata) cold-load on miss, so they keep the grace-period
    # skip as an optimization and leave this False.
    repair_miss_during_grace_period: bool = False

    # Team columns the refresh/warm path reads off each Team object. When set,
    # select_expiring_teams narrows its SELECT to these columns via .only()
    # instead of fetching the whole row. This keeps the refresh working when a Team
    # column added by a migration the read replica hasn't applied yet would otherwise
    # make `SELECT *` raise UndefinedColumn (the replica lags on posthog_team DDL).
    # Must list every Team field the config's update_fn/load_fn reads; related fields
    # (organization/project) come via select_related and don't need listing, but the
    # FK columns (organization_id, project_id) do. Leave None to select all columns.
    refresh_only_fields: list[str] | None = None

    # Optional write guard: given (key, payload), returns True to skip the write. Used
    # to veto caching an emptied group_type_mapping over populated data when personhog
    # lags. Applied by the verifier's direct db_data write and the self-heal drain; a
    # veto is neither a fix nor a failure. `update_fn` paths already guard internally.
    should_skip_write: Callable[[Any, dict], bool] | None = None

    # Optional routing hook for the expiry refresh sweep, called per team before the
    # sweep would call update_fn. True hands the refresh to another builder, which
    # makes the sweep skip its own build and count the team as enqueued. Unset, the
    # sweep only ever builds, which is what every cache that has not opted in gets.
    # The hook owns its own gating, so a cache can ramp the handover per team. A hook
    # that raises makes the sweep count the team as failed and skip the build, so it
    # should swallow a gate failure it can decide around, and raise only where failed
    # is the reading it wants.
    # Takes a team id rather than a Team: `refresh_only_fields` defers most columns on
    # the Team the sweep loads, so a hook reading any other field would trigger a lazy
    # refetch, or fail outright against a read replica that has not applied the column.
    route_refresh_fn: Callable[[int], bool] | None = None

    # Optional attribution of a team's primary cache writer, used to label verifier
    # fixes. During a dual-writer migration (Python Celery builder vs Rust Kafka
    # builder) the verifier is the parity oracle: a fix on a team owned by one writer
    # signals that writer diverged, which an unattributed fix counter blends into the
    # other writer's baseline repair noise. Takes a team id, returns a short static
    # label value (e.g. "python", "rust", "unknown"). None labels every fix "python".
    get_primary_writer_fn: Callable[[int], str] | None = None

    # Lowest fraction of the cache's TTL a refreshed entry may be given. A flat refresh TTL
    # preserves whatever bunching the entries already have and never widens it, so a cohort
    # written together keeps coming due together for as long as the cache lives. The bound is
    # a fraction rather than a duration because the sweep serves every hypercache, and their
    # TTLs span a minute to a month.
    refresh_ttl_min_fraction: float | None = None

    def __post_init__(self) -> None:
        if self.refresh_ttl_min_fraction is not None and not 0 < self.refresh_ttl_min_fraction <= 1:
            raise ValueError(f"refresh_ttl_min_fraction must be within (0, 1], got {self.refresh_ttl_min_fraction}")

    # Derived properties (computed from required properties using conventions)
    @property
    def namespace(self) -> str:
        """Cache namespace from HyperCache (e.g., "feature_flags", "team_metadata")."""
        return self.hypercache.namespace

    @property
    def cache_display_name(self) -> str:
        """Human-readable cache name for display (e.g., "flags", "team metadata")."""
        return self.cache_name.replace("_", " ")

    @property
    def _django_key_prefix(self) -> str:
        """Get Django cache key prefix (e.g., 'posthog:1:')."""
        # Django redis cache uses KEY_PREFIX + VERSION to build the full prefix
        # Default version is 1, resulting in "posthog:1:" prefix
        cache_client = self.hypercache.cache_client
        key_prefix = getattr(cache_client, "key_prefix", "")
        version = getattr(cache_client, "version", 1)
        if key_prefix:
            return f"{key_prefix}:{version}:"
        return ""

    @property
    def redis_pattern(self) -> str:
        """Redis key pattern for scanning all cache entries."""
        prefix = "team_tokens" if self.hypercache.token_based else "teams"
        django_prefix = self._django_key_prefix
        return f"{django_prefix}cache/{prefix}/*/{self.namespace}/*"

    @property
    def redis_stats_pattern(self) -> str:
        """Specific Redis pattern for stats (includes value file)."""
        prefix = "team_tokens" if self.hypercache.token_based else "teams"
        django_prefix = self._django_key_prefix
        return f"{django_prefix}cache/{prefix}/*/{self.namespace}/{self.hypercache.value}"

    @property
    def log_prefix(self) -> str:
        """Prefix for log messages (e.g., "flags caches", "team metadata caches")."""
        return f"{self.cache_display_name} caches"

    @property
    def management_command_name(self) -> str:
        """Name of management command for detailed analysis."""
        return f"analyze_{self.cache_name}_cache_sizes"

    def get_teams_queryset(self) -> "QuerySet":
        """Return the base queryset of teams to process, falling back to all teams."""
        if self.get_teams_queryset_fn is not None:
            return self.get_teams_queryset_fn()
        return Team.objects.all()

    def narrow_team_queryset(
        self, queryset: "QuerySet[Team]", *, extra_fields: tuple[str, ...] = ()
    ) -> "QuerySet[Team]":
        """Select related org/project and restrict Team columns to refresh_only_fields.

        The library warm, refresh, and verify paths and the management commands all
        route through this so a Team column the read replica hasn't migrated yet
        can't turn their `SELECT *` into an UndefinedColumn error (see the
        refresh_only_fields field comment). Only Team columns are narrowed:
        org/project rows are still fully selected.

        extra_fields adds Team columns a caller needs beyond refresh_only_fields
        (e.g. the management commands print team.name) without widening the hot
        cron SELECTs for every config.
        """
        queryset = queryset.select_related("organization", "project")
        if self.refresh_only_fields is not None:
            queryset = queryset.only(*self.refresh_only_fields, *extra_fields)
        return queryset


def warm_caches(
    config: HyperCacheManagementConfig,
    batch_size: int = 1000,
    stagger_ttl: bool = True,
    min_ttl_days: int = 5,
    max_ttl_days: int = 7,
    team_ids: list[int] | None = None,
    progress_callback: Callable[[int, int, int, int], None] | None = None,
    batch_start_callback: Callable[[int, int], None] | None = None,
) -> tuple[int, int]:
    """
    Warm cache for teams (all or specific subset).

    Run as a management command for initial cache build. Processes teams in batches
    with staggered TTLs to avoid
    synchronized expiration. Continues on errors.

    Uses persistent database connection to avoid connection overhead across batches.
    With CONN_MAX_AGE=0, each query creates a new connection (20-50ms overhead).
    By maintaining a single connection, we eliminate this overhead for batch operations.

    Args:
        config: Cache configuration specifying which cache to warm
        batch_size: Number of teams to process at a time
        stagger_ttl: If True, randomize TTLs between min/max to avoid synchronized expiration
        min_ttl_days: Minimum TTL in days (when staggering)
        max_ttl_days: Maximum TTL in days (when staggering)
        team_ids: Optional list of team IDs to warm. Bypasses config scoping when provided.
            If None, warms teams from config.get_teams_queryset().
        progress_callback: Optional callback for progress reporting.
            Called with (processed, total, successful, failed) after each batch.
        batch_start_callback: Optional callback called before each batch starts.
            Called with (batch_number, batch_size) where batch_number is 1-indexed.

    Returns:
        Tuple of (successful_updates, failed_updates)
    """
    # Establish persistent database connection for batch operations
    # This avoids connection overhead (20-50ms per query) across all batches
    # Skip in tests to avoid interfering with test database management
    use_connection_pooling = not settings.TEST

    if use_connection_pooling:
        connection.ensure_connection()

    try:
        if team_ids:
            teams_queryset = config.narrow_team_queryset(Team.objects.filter(id__in=team_ids))
        else:
            teams_queryset = config.narrow_team_queryset(config.get_teams_queryset())

        total_teams = teams_queryset.count()

        logger.info(
            f"Starting {config.log_prefix} warm",
            total_teams=total_teams,
            batch_size=batch_size,
            stagger_ttl=stagger_ttl,
            specific_teams=team_ids is not None,
        )

        successful = 0
        failed = 0
        processed = 0
        batch_number = 0

        last_id = 0
        while True:
            batch = list(teams_queryset.filter(id__gt=last_id).order_by("id")[:batch_size])
            if not batch:
                break

            batch_number += 1

            # Notify caller that batch is starting
            if batch_start_callback:
                batch_start_callback(batch_number, len(batch))

            # Pre-load data for all teams in batch if the hypercache has batch loading
            batch_data = None
            if config.hypercache.batch_load_fn:
                try:
                    batch_data = config.hypercache.batch_load_fn(batch)
                except Exception as e:
                    logger.warning(
                        f"Batch load failed for {config.log_prefix}, falling back to individual loads",
                        error=str(e),
                        error_type=type(e).__name__,
                    )

            for team in batch:
                try:
                    # Calculate TTL for this team
                    if stagger_ttl:
                        ttl_seconds = random.randint(min_ttl_days * 24 * 3600, max_ttl_days * 24 * 3600)
                    else:
                        ttl_seconds = None

                    # Use pre-loaded data if available (set_cache_value tracks expiry automatically)
                    if batch_data and team.id in batch_data:
                        config.hypercache.set_cache_value(team, batch_data[team.id], ttl=ttl_seconds)
                        successful += 1
                    elif config.update_fn(team, ttl=ttl_seconds):
                        successful += 1
                    else:
                        failed += 1
                except Exception as e:
                    logger.warning(
                        f"Failed to warm {config.log_prefix[:-1]} for team",
                        team_id=team.id,
                        error=str(e),
                        error_type=type(e).__name__,
                    )
                    capture_exception(e)
                    failed += 1

                processed += 1

            last_id = batch[-1].id

            # Report progress via callback after each batch
            if progress_callback:
                progress_callback(processed, total_teams, successful, failed)

            if processed % (batch_size * 10) == 0:
                logger.info(
                    f"{config.log_prefix.capitalize()} warm progress",
                    processed=processed,
                    total=total_teams,
                    successful=successful,
                    failed=failed,
                    percent=round(100 * processed / total_teams, 1),
                )

        logger.info(
            f"{config.log_prefix.capitalize()} warm completed",
            total_teams=total_teams,
            successful=successful,
            failed=failed,
        )

        return successful, failed
    finally:
        # Close the connection only if we opened it (not in tests)
        if use_connection_pooling:
            connection.close()


def get_cache_stats(config: HyperCacheManagementConfig) -> dict[str, Any]:
    """
    Get statistics about a HyperCache.

    Scans Redis to calculate coverage, TTL distribution, and memory estimates.
    Updates Prometheus gauges with the latest metrics.

    Uses Redis pipelining to batch operations and reduce network round trips
    by ~90% (e.g., 100K individual calls → 100 batched calls).

    Args:
        config: Cache configuration specifying which cache to analyze

    Returns:
        Dictionary with cache statistics including size information
    """
    try:
        redis_client = get_client(config.hypercache.redis_url)

        total_keys = 0
        ttl_buckets = {
            "expired": 0,
            "expires_1h": 0,
            "expires_24h": 0,
            "expires_7d": 0,
            "expires_later": 0,
        }

        sample_sizes: list[int] = []
        sample_limit = CACHE_SIZE_SAMPLE_LIMIT

        # Use pipelining to batch Redis operations and reduce network round trips
        pipeline_batch_size = REDIS_PIPELINE_BATCH_SIZE
        pipeline = redis_client.pipeline(transaction=False)
        batch_keys: list[bytes] = []

        for key in redis_client.scan_iter(match=config.redis_stats_pattern, count=1000):
            # Queue TTL command in pipeline
            pipeline.ttl(key)
            batch_keys.append(key)

            # Process batch when we hit the batch size
            if len(batch_keys) >= pipeline_batch_size:
                ttls = pipeline.execute()

                # Process TTL results
                for ttl in ttls:
                    total_keys += 1

                    if ttl <= 0:
                        ttl_buckets["expired"] += 1
                    elif ttl <= 3600:
                        ttl_buckets["expires_1h"] += 1
                    elif ttl <= 86400:
                        ttl_buckets["expires_24h"] += 1
                    elif ttl <= 604800:
                        ttl_buckets["expires_7d"] += 1
                    else:
                        ttl_buckets["expires_later"] += 1

                # Reset for next batch
                batch_keys = []
                pipeline = redis_client.pipeline(transaction=False)

        # Process remaining keys in the last batch
        if batch_keys:
            ttls = pipeline.execute()

            for ttl in ttls:
                total_keys += 1

                if ttl <= 0:
                    ttl_buckets["expired"] += 1
                elif ttl <= 3600:
                    ttl_buckets["expires_1h"] += 1
                elif ttl <= 86400:
                    ttl_buckets["expires_24h"] += 1
                elif ttl <= 604800:
                    ttl_buckets["expires_7d"] += 1
                else:
                    ttl_buckets["expires_later"] += 1

        # Sample memory usage for a subset of keys (up to sample_limit)
        # Use a second scan with pipelining for memory sampling
        if total_keys > 0:
            pipeline = redis_client.pipeline(transaction=False)
            sampled_keys = 0

            for key in redis_client.scan_iter(match=config.redis_stats_pattern, count=100):
                if sampled_keys >= sample_limit:
                    break

                pipeline.memory_usage(key)
                sampled_keys += 1

            if sampled_keys > 0:
                try:
                    memory_results = pipeline.execute()
                    sample_sizes = [mem for mem in memory_results if mem is not None]
                except Exception as e:
                    logger.warning(f"Failed to sample memory usage for {config.log_prefix}", error=str(e))

        total_teams = Team.objects.count()
        coverage_percent = (total_keys / total_teams * 100) if total_teams else 0

        size_stats = {}
        estimated_total_bytes: int | None = None
        if sample_sizes:
            avg_size = statistics.mean(sample_sizes)
            estimated_total_bytes = int(avg_size * total_keys)

            size_stats = {
                "sample_count": len(sample_sizes),
                "avg_size_bytes": int(avg_size),
                "median_size_bytes": int(statistics.median(sample_sizes)),
                "min_size_bytes": min(sample_sizes),
                "max_size_bytes": max(sample_sizes),
                "estimated_total_mb": round(estimated_total_bytes / (1024 * 1024), 2),
            }

        # Get expiry tracking count using ZCARD (O(1) operation)
        expiry_tracked_count = 0
        if config.hypercache.expiry_sorted_set_key:
            expiry_tracked_count = redis_client.zcard(config.hypercache.expiry_sorted_set_key)

        # Push metrics to Pushgateway for single-value display in Grafana
        push_hypercache_stats_metrics(
            namespace=config.namespace,
            cache_name=config.cache_name,
            coverage_percent=coverage_percent,
            entries_total=total_keys,
            expiry_tracked_total=expiry_tracked_count,
            size_bytes=estimated_total_bytes,
        )

        return {
            "total_cached": total_keys,
            "total_teams": total_teams,
            "expiry_tracked": expiry_tracked_count,
            "cache_coverage": f"{coverage_percent:.1f}%",
            "cache_coverage_percent": coverage_percent,
            "ttl_distribution": ttl_buckets,
            "size_statistics": size_stats,
            "namespace": config.hypercache.namespace,
            "note": f"Run 'python manage.py {config.management_command_name}' for detailed analysis",
        }

    except Exception as e:
        logger.exception(f"Error getting {config.log_prefix} stats", error=str(e))
        return {
            "error": str(e),
            "namespace": config.hypercache.namespace,
        }


def batch_check_expiry_tracking(
    teams: list[Team],
    config: HyperCacheManagementConfig,
) -> dict[str | int, bool]:
    """
    Check if teams are tracked in the expiry sorted set using pipelining.

    Uses Redis ZSCORE in a pipeline to efficiently check multiple teams
    in a single network round trip per batch.

    Args:
        teams: List of Team objects to check
        config: HyperCache management config

    Returns:
        Dict mapping team identifier (api_token or id) to True (tracked) or False (not tracked)
    """
    if not config.hypercache.expiry_sorted_set_key:
        # No expiry tracking configured - treat all teams as tracked
        return {config.hypercache.get_cache_identifier(team): True for team in teams}

    redis_client = get_client(config.hypercache.redis_url)
    results: dict[str | int, bool] = {}

    for i in range(0, len(teams), REDIS_PIPELINE_BATCH_SIZE):
        batch = teams[i : i + REDIS_PIPELINE_BATCH_SIZE]
        pipeline = redis_client.pipeline(transaction=False)
        identifiers: list[str | int] = []

        for team in batch:
            identifier = config.hypercache.get_cache_identifier(team)
            identifiers.append(identifier)
            pipeline.zscore(config.hypercache.expiry_sorted_set_key, str(identifier))

        scores = pipeline.execute()

        for identifier, score in zip(identifiers, scores):
            # ZSCORE returns None if member doesn't exist
            results[identifier] = score is not None

    return results


@frozen
class OrphanedTokenSweepResult:
    tokens_checked: int
    orphaned_tokens: tuple[str, ...]
    failed_tokens: tuple[str, ...]


def existing_team_identifiers(field: Literal["api_token", "id"], identifiers: Iterable[str | int]) -> set[str | int]:
    """Return the identifiers that a Team row on the Postgres primary still has."""
    # The primary avoids replica lag, which would report a team created moments ago as missing.
    teams = Team.objects.using(DEFAULT_DB_ALIAS)
    if field == "api_token":
        return set(teams.filter(api_token__in=identifiers).values_list("api_token", flat=True))
    return set(teams.filter(id__in=identifiers).values_list("id", flat=True))


def sweep_orphaned_token_entries(
    hypercache: HyperCache,
    *,
    delete: bool,
    limit: int | None = None,
    batch_size: int = 1000,
) -> OrphanedTokenSweepResult:
    """Find the object-storage entries of a token-based cache whose token no team has, and optionally delete them.

    An entry is orphaned only when Postgres has no Team row with its token. The payload is never read.
    The sweep checks every listed token before it deletes any entry.
    A failed listing or Team lookup raises, so the sweep deletes nothing.
    A failed delete is logged and recorded in failed_tokens, and the sweep continues.
    The sweep stops after `limit` orphaned entries.
    """
    tokens_checked = 0
    orphaned: list[str] = []
    for batch in batched(hypercache.iter_object_storage_tokens(), batch_size, strict=False):
        tokens_checked += len(batch)
        existing = existing_team_identifiers("api_token", batch)
        orphaned.extend(token for token in batch if token not in existing)
        if limit is not None and len(orphaned) >= limit:
            del orphaned[limit:]
            break

    failed: list[str] = []
    if delete:
        for token in orphaned:
            masked_token = mask_key_value(token)
            try:
                # The sweep finds entries only by listing object storage. The object goes last, so a
                # failed Redis delete leaves it in place and the next sweep finds the token again.
                hypercache.delete_cache_entry(token, kinds=["redis"], strict_mirror=True)
                hypercache.delete_cache_entry(token, kinds=["s3"])
                logger.info("Deleted orphaned cache entry", namespace=hypercache.namespace, token=masked_token)
            except Exception as e:
                logger.exception(
                    "Failed to delete orphaned cache entry", namespace=hypercache.namespace, token=masked_token
                )
                capture_exception(e)
                failed.append(token)

    return OrphanedTokenSweepResult(
        tokens_checked=tokens_checked,
        orphaned_tokens=tuple(orphaned),
        failed_tokens=tuple(failed),
    )
