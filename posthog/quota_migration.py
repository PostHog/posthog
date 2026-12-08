import random
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import field, replace
from functools import cache, partial
from math import inf
from time import monotonic, perf_counter, sleep, time

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

import structlog
from prometheus_client import Counter, Gauge, Histogram
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    RedisClusterException,
    TimeoutError as RedisTimeoutError,
)

from posthog.dataclasses import frozen
from posthog.quota_redis import (
    ROWS_SYNCED_LIMIT_KEY,
    QuotaRedisClient,
    QuotaRedisInitializationBusy,
    get_secondary_quota_redis_client,
    parse_quota_redis_url,
    reconcile_quota_set,
    rows_synced_snapshot_cutoff,
)
from posthog.redis import get_client

logger = structlog.get_logger(__name__)

QUOTA_SECONDARY_OPERATIONS = Counter(
    "billing_quota_secondary_operations_total", "Optional quota Redis operations", ["operation", "result"]
)
QUOTA_SHADOW_READ_COMPARISONS = Counter(
    "billing_quota_shadow_read_comparisons_total",
    "Sampled quota reads compared between shared Redis and the optional store",
    ["function", "resource", "result", "error"],
)
QUOTA_SHADOW_READ_DURATION = Histogram(
    "billing_quota_shadow_read_duration_seconds",
    "Client-side duration of sampled quota reads that the optional store answered",
    ["function"],
    buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
)
SECONDARY_RETRY_DELAY_SECONDS = 30
SECONDARY_READ_RETRY_DELAY_SECONDS = 5
# Covers the optional store's snapshot and reconcile in one quota run, not the time between them.
QUOTA_SECONDARY_RUN_BUDGET_SECONDS = 300.0
QUOTA_READ_PAGE_SIZE = 5_000
QUOTA_READ_RETRY_DELAYS_SECONDS = (1.0, 2.0)
# A cluster client that times out drops its only seed node, so redis-py raises RedisClusterException, not the timeout.
_QUOTA_READ_RETRY_ERRORS = (RedisClusterException, RedisConnectionError, RedisTimeoutError)
_retry_after: dict[str, float] = {}
# Reads keep their own cooldown so a slow read never stops the dual writes that keep the copy correct.
_read_retry_after: dict[str, float] = {}

QUOTA_MIGRATION_ENABLED = Gauge(
    "billing_quota_migration_enabled",
    "Whether this deployment has an optional quota Redis configured",
    multiprocess_mode="livemax",
)
QUOTA_MIGRATION_STARTED = Gauge(
    "billing_quota_migration_started_timestamp_seconds",
    "When this deployment began waiting for its first quota comparison",
    multiprocess_mode="livemax",
)

QUOTA_COMPARE_MISMATCHES = Gauge(
    "billing_quota_compare_mismatches",
    "Quota members with an unchanged difference after rechecking",
    ["key"],
    multiprocess_mode="mostrecent",
)
QUOTA_COMPARE_LAST_SUCCESS = Gauge(
    "billing_quota_compare_last_success_timestamp_seconds",
    "Last completed quota Redis comparison",
    multiprocess_mode="max",
)
QUOTA_COMPARE_FAILURES = Counter("billing_quota_compare_failures_total", "Failed quota Redis comparisons")


class SecondaryQuotaStoreUnavailable(Exception):
    pass


class SecondaryQuotaStoreInCooldown(SecondaryQuotaStoreUnavailable):
    pass


def _run_with_cooldown[T](
    operation: str,
    callback: Callable[[QuotaRedisClient], T],
    *,
    resource: str,
    maintenance: bool,
    retry_after: dict[str, float],
    retry_delay: float,
) -> T:
    url = settings.QUOTA_LIMITING_REDIS_URL
    if not url:
        raise SecondaryQuotaStoreUnavailable
    if monotonic() < retry_after.get(url, 0):
        QUOTA_SECONDARY_OPERATIONS.labels(operation=operation, result="cooldown").inc()
        raise SecondaryQuotaStoreInCooldown
    try:
        client = get_secondary_quota_redis_client(maintenance=maintenance)
        if client is None:
            raise SecondaryQuotaStoreUnavailable
        result = callback(client)
    except SecondaryQuotaStoreUnavailable:
        raise
    except QuotaRedisInitializationBusy as error:
        # Another thread of this process is building the client. That says nothing about the store, so no cooldown.
        QUOTA_SECONDARY_OPERATIONS.labels(operation=operation, result="busy").inc()
        raise SecondaryQuotaStoreUnavailable from error
    except Exception as error:
        # Include configuration/discovery failures: even an invalid optional URL must
        # leave shared Redis authoritative. A dead store costs one timeout per cooldown.
        retry_after[url] = monotonic() + retry_delay
        QUOTA_SECONDARY_OPERATIONS.labels(operation=operation, result="failure").inc()
        logger.warning(
            "quota_secondary_operation_failed", operation=operation, resource=resource, error_type=type(error).__name__
        )
        raise SecondaryQuotaStoreUnavailable from error
    QUOTA_SECONDARY_OPERATIONS.labels(operation=operation, result="success").inc()
    return result


def run_secondary_quota_operation[T](
    operation: str, callback: Callable[[QuotaRedisClient], T], *, resource: str, maintenance: bool = False
) -> T | None:
    """Best-effort migration work must never fail a successful shared Redis write."""
    try:
        return _run_with_cooldown(
            operation,
            callback,
            resource=resource,
            maintenance=maintenance,
            retry_after=_retry_after,
            retry_delay=SECONDARY_RETRY_DELAY_SECONDS,
        )
    except SecondaryQuotaStoreUnavailable:
        return None


def _usable_copy_url(url: str, *, cluster: bool) -> bool:
    try:
        parse_quota_redis_url(url, cluster=cluster)
    except (ValueError, ImproperlyConfigured):
        return False
    return True


@cache
def _effective_read_mode(mode: str, url: str | None, cluster: bool) -> str:
    """Cached per configuration, so a bad setting logs one error per process."""
    if mode == "disabled":
        return mode
    if mode not in ("shadow", "live"):
        reason = "unknown_mode"
    elif not url:
        reason = "missing_url"
    elif not _usable_copy_url(url, cluster=cluster):
        reason = "invalid_url"
    else:
        return mode
    # A URL parse error can repeat the URL and its password, so the log carries neither.
    logger.error("quota_read_mode_disabled", mode=mode, reason=reason)
    return "disabled"


def quota_read_mode() -> str:
    """`disabled`, `shadow` or `live`. A bad mode, or a copy URL the client cannot use, reads as `disabled`."""
    return _effective_read_mode(
        settings.QUOTA_LIMITING_REDIS_READ_MODE,
        settings.QUOTA_LIMITING_REDIS_URL,
        settings.QUOTA_LIMITING_REDIS_CLUSTER_ENABLED,
    )


def quota_reads_use_secondary() -> bool:
    return quota_read_mode() == "live"


def quota_shadow_read_sampled() -> bool:
    return quota_read_mode() == "shadow" and random.random() < settings.QUOTA_LIMITING_REDIS_SHADOW_READ_RATE


def read_secondary_quota_store[T](operation: str, callback: Callable[[QuotaRedisClient], T], *, resource: str) -> T:
    """Raises SecondaryQuotaStoreUnavailable and never reads shared Redis instead, so the caller decides the answer."""
    return _run_with_cooldown(
        operation,
        callback,
        resource=resource,
        maintenance=False,
        retry_after=_read_retry_after,
        retry_delay=SECONDARY_READ_RETRY_DELAY_SECONDS,
    )


def _shadow_read_error_label(error: SecondaryQuotaStoreUnavailable) -> str:
    if isinstance(error, SecondaryQuotaStoreInCooldown):
        return "cooldown"
    cause = error.__cause__
    if cause is None:
        return "not_connected"
    if isinstance(cause, QuotaRedisInitializationBusy):
        return "busy"
    if isinstance(cause, RedisClusterException):
        cause = cause.__cause__ or cause.__context__
    if isinstance(cause, RedisTimeoutError):
        # redis-py raises this exact text when the TCP connect, not a command, runs past socket_connect_timeout.
        return "not_connected" if str(cause) == "Timeout connecting to server" else "timeout"
    if isinstance(cause, RedisConnectionError):
        return "not_connected"
    return "other"


def shadow_read_secondary_quota_store[T](
    operation: str,
    callback: Callable[[QuotaRedisClient], T],
    differs: Callable[[T], bool],
    *,
    function: str,
    resource: str,
    key: str,
) -> None:
    """Counts how the copy compares with the shared answer the caller returns. A failed copy read or compare counts
    as an error and never raises into the caller."""
    started = perf_counter()
    try:
        copy_answer = read_secondary_quota_store(operation, callback, resource=key)
    except SecondaryQuotaStoreUnavailable as error:
        QUOTA_SHADOW_READ_COMPARISONS.labels(
            function=function, resource=resource, result="error", error=_shadow_read_error_label(error)
        ).inc()
        return
    QUOTA_SHADOW_READ_DURATION.labels(function=function).observe(perf_counter() - started)
    try:
        result = "mismatch" if differs(copy_answer) else "match"
    except Exception as error:
        QUOTA_SHADOW_READ_COMPARISONS.labels(
            function=function, resource=resource, result="error", error="compare"
        ).inc()
        logger.warning("quota_shadow_read_compare_failed", function=function, error_type=type(error).__name__)
        return
    QUOTA_SHADOW_READ_COMPARISONS.labels(function=function, resource=resource, result=result, error="none").inc()


def _read_retries() -> Iterator[tuple[int, float]]:
    return enumerate(QUOTA_READ_RETRY_DELAYS_SECONDS, start=1)


def _retry_secondary_read[T](
    client: QuotaRedisClient,
    key: str,
    deadline: float,
    retries: Iterator[tuple[int, float]],
    read: Callable[[QuotaRedisClient], T],
) -> tuple[QuotaRedisClient, T]:
    try:
        return client, read(client)
    except _QUOTA_READ_RETRY_ERRORS as error:
        failure = error
    for attempt, delay in retries:
        if monotonic() + delay >= deadline:
            break
        logger.warning("quota_secondary_read_retry", key=key, attempt=attempt, error_type=type(failure).__name__)
        sleep(delay)
        try:
            retry_client = get_secondary_quota_redis_client(maintenance=True)
            if retry_client is None:
                break
            return retry_client, read(retry_client)
        except _QUOTA_READ_RETRY_ERRORS as error:
            failure = error
    raise failure


def _scan_page(client: QuotaRedisClient, key: str, cursor: int) -> tuple[int, list[tuple[bytes, float]]]:
    return client.zscan(key, cursor, count=QUOTA_READ_PAGE_SIZE)


def _read_quota_set(
    client: QuotaRedisClient, key: str, retries: Iterator[tuple[int, float]], deadline: float = inf
) -> tuple[QuotaRedisClient, dict[bytes, float]]:
    # Concurrent web writes shift ZRANGE ranks between pages. ZSCAN returns every member that stays
    # present for the whole scan and can return a member twice, so the dict keeps one score per member.
    scores: dict[bytes, float] = {}
    cursor = 0
    while True:
        if monotonic() >= deadline:
            raise TimeoutError("Quota Redis run budget exceeded")
        client, (cursor, page) = _retry_secondary_read(
            client, key, deadline, retries, partial(_scan_page, key=key, cursor=cursor)
        )
        scores.update(page)
        if cursor == 0:
            return client, scores


@frozen
class QuotaReconciliationSnapshots:
    shared: Mapping[str, Sequence[str]] = field(repr=False)
    secondary: Mapping[str, Sequence[str]] | None = field(repr=False)
    secondary_budget_seconds_left: float
    shared_rows_synced_cutoff: int | None = None
    secondary_rows_synced_cutoff: int | None = None

    def without_tokens(self, protected_tokens: set[str]) -> "QuotaReconciliationSnapshots":
        def exclude(snapshot: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
            return {
                key: [token for token in tokens if token not in protected_tokens] for key, tokens in snapshot.items()
            }

        return replace(
            self,
            shared=exclude(self.shared),
            secondary=None if self.secondary is None else exclude(self.secondary),
        )


def snapshot_quota_stores(selected: Mapping[str, Sequence[str]]) -> QuotaReconciliationSnapshots:
    """Every store removes only tokens it contained before this quota run's decisions."""
    now = timezone.now().timestamp()
    deadline = monotonic() + QUOTA_SECONDARY_RUN_BUDGET_SECONDS
    # One retry allowance for all keys, because the snapshot delays the shared writes that follow it.
    retries = _read_retries()

    def read(client: QuotaRedisClient) -> tuple[dict[str, list[str]], int | None]:
        started = monotonic()
        client, cutoff = _retry_secondary_read(
            client, ROWS_SYNCED_LIMIT_KEY, deadline, retries, lambda c: rows_synced_snapshot_cutoff(c, selected)
        )
        if cutoff is not None:
            # A retried read returns a later Redis time. Move it back to the first attempt, so clears made
            # during the retry delay still block this run's limits. An earlier cutoff only blocks more limits.
            cutoff -= int((monotonic() - started) * 1_000_000)
        snapshot: dict[str, list[str]] = {}
        for key in selected:
            client, scores = _read_quota_set(client, key, retries, deadline)
            snapshot[key] = [token.decode("utf-8") for token, score in scores.items() if score >= now]
        return snapshot, cutoff

    shared_cutoff = rows_synced_snapshot_cutoff(get_client(), selected) if ROWS_SYNCED_LIMIT_KEY in selected else None
    secondary = run_secondary_quota_operation("snapshot", read, resource="snapshot", maintenance=True)
    return QuotaReconciliationSnapshots(
        shared=selected,
        secondary=None if secondary is None else secondary[0],
        secondary_budget_seconds_left=max(deadline - monotonic(), 0.0),
        shared_rows_synced_cutoff=shared_cutoff,
        secondary_rows_synced_cutoff=None if secondary is None else secondary[1],
    )


def reconcile_secondary_quota_sets(
    store_snapshots: QuotaReconciliationSnapshots, tokens_by_key: Mapping[str, Mapping[str, int]]
) -> None:
    """Writes a quota run's verdicts to the optional store, within what is left of the run budget."""
    secondary_snapshot = store_snapshots.secondary
    if secondary_snapshot is None:
        return
    now = timezone.now().timestamp()
    run_deadline = monotonic() + store_snapshots.secondary_budget_seconds_left
    skipped_sets = 0
    for key, tokens in tokens_by_key.items():
        if monotonic() >= run_deadline:
            skipped_sets += 1
            QUOTA_SECONDARY_OPERATIONS.labels(operation="reconcile", result="run_budget_exceeded").inc()
            continue
        run_secondary_quota_operation(
            "reconcile",
            partial(
                reconcile_quota_set,
                key=key,
                snapshot_tokens=secondary_snapshot[key],
                tokens=tokens,
                now=now,
                run_deadline=run_deadline,
                rows_synced_cutoff=store_snapshots.secondary_rows_synced_cutoff
                if key == ROWS_SYNCED_LIMIT_KEY
                else None,
            ),
            resource=key,
            maintenance=True,
        )
    if skipped_sets:
        logger.warning("quota_secondary_run_budget_exceeded", skipped_sets=skipped_sets)


@frozen
class _QuotaScoreDifference:
    shared: float | None
    secondary: float | None


def compare_quota_stores(keys: Sequence[str]) -> bool:
    """Compare full membership and scores, excluding differences that change during recheck."""
    if not settings.QUOTA_LIMITING_REDIS_URL:
        return False
    try:
        shared = get_client(settings.REDIS_READER_URL or settings.REDIS_URL)
        configured_secondary = get_secondary_quota_redis_client(maintenance=True)
        if configured_secondary is None:
            return False
        secondary = configured_secondary
        retries = _read_retries()

        def differences(key: str) -> dict[bytes, _QuotaScoreDifference]:
            nonlocal secondary
            shared_scores = dict(shared.zrange(key, 0, -1, withscores=True))
            secondary, secondary_scores = _read_quota_set(secondary, key, retries)
            return {
                token: _QuotaScoreDifference(shared=shared_scores.get(token), secondary=secondary_scores.get(token))
                for token in shared_scores.keys() | secondary_scores.keys()
                if shared_scores.get(token) != secondary_scores.get(token)
            }

        initial = {key: differences(key) for key in keys}
        counts = dict.fromkeys(keys, 0)
        if any(initial.values()):
            sleep(2)
            for key, first in initial.items():
                if first:
                    second = differences(key)
                    counts[key] = sum(second.get(token) == value for token, value in first.items())
    except Exception as error:
        # Preserve the last result and its timestamp. Missing data cannot establish parity.
        QUOTA_COMPARE_FAILURES.inc()
        logger.warning("quota_comparison_failed", error_type=type(error).__name__)
        return False
    for key, count in counts.items():
        QUOTA_COMPARE_MISMATCHES.labels(key=key).set(count)
    QUOTA_COMPARE_LAST_SUCCESS.set(time())
    return True
