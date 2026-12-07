from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Optional, Protocol, cast

from django.core.cache import caches

import structlog
from prometheus_client import Counter

from posthog.caching.redis_cluster_connection_factory import QUERY_CACHE_ALIAS

logger = structlog.get_logger(__name__)

QUERY_FAILURE_CACHE_COUNTER = Counter(
    "posthog_query_failure_cache_total",
    "Circuit-breaker activity for queries that keep failing deterministically",
    labelnames=["action", "kind"],
)

# A kind names a failure class that repeats on retry; transient conditions must never get one.
FailureKind = Literal["memory_limit", "timeout", "too_slow", "query_size", "too_many_bytes"]

Budget = Literal["interactive", "extended"]
BUDGET_INTERACTIVE: Budget = "interactive"
BUDGET_EXTENDED: Budget = "extended"


@dataclass(frozen=True)
class KindPolicy:
    open_threshold: int
    max_backoff: timedelta
    timeout_independent: bool


KIND_POLICIES: dict[FailureKind, KindPolicy] = {
    "memory_limit": KindPolicy(open_threshold=1, max_backoff=timedelta(hours=4), timeout_independent=True),
    "timeout": KindPolicy(open_threshold=3, max_backoff=timedelta(hours=4), timeout_independent=False),
    "too_slow": KindPolicy(open_threshold=3, max_backoff=timedelta(hours=4), timeout_independent=False),
    "query_size": KindPolicy(open_threshold=1, max_backoff=timedelta(hours=4), timeout_independent=True),
    "too_many_bytes": KindPolicy(open_threshold=1, max_backoff=timedelta(hours=4), timeout_independent=True),
}

BASE_BACKOFF = timedelta(minutes=2)
WARMING_BASE_BACKOFF = timedelta(hours=2)
RECORD_TTL = timedelta(hours=24)


@dataclass(frozen=True)
class QueryFailureRecord:
    kind: FailureKind
    detail: str
    consecutive_failures: int
    last_failed_at: datetime
    open_until: Optional[datetime]
    budget: Budget = BUDGET_INTERACTIVE
    # The pointer to the stored query scan the runner put on the original failure, so a replay
    # carries it the way the first failure did.
    cache_key: Optional[str] = None
    query_scan: Optional[dict[str, Any]] = None
    # The end of the time range the failed run read, for a runner whose reads grow over time. A later run of a range
    # that ends at or after it reads at least as much, so the failure proves that run fails too.
    read_until: Optional[datetime] = None

    @property
    def is_open(self) -> bool:
        return self.open_until is not None and datetime.now(UTC) < self.open_until

    def forbids(self, budget: Budget) -> bool:
        """A failure observed under the extended budget forbids every run, and timeout-independent
        kinds forbid regardless. A failure observed under the interactive budget does not forbid
        extended-budget runs, which get more execution time and may well succeed."""
        if KIND_POLICIES[self.kind].timeout_independent or self.budget == BUDGET_EXTENDED:
            return True
        return budget == BUDGET_INTERACTIVE


class QueryFailureBreaker(Protocol):
    """What a query run reads and writes on its breaker. A query runner that a product facade hands out returns its
    breaker under this type, because a facade may hand out a core Protocol but not a core class."""

    def get_open(self) -> Optional[QueryFailureRecord]: ...

    def record_failure(
        self,
        kind: FailureKind,
        detail: str,
        budget: Budget = ...,
        *,
        cache_key: Optional[str] = None,
        query_scan: Optional[dict[str, Any]] = None,
    ) -> Optional[QueryFailureRecord]: ...

    def clear(self) -> None: ...


class QueryFailureCache:
    """Per-cache-key circuit breaker for deterministically failing queries.

    Failures are counted per query cache key; once the kind's open threshold is reached, the
    breaker opens and requests that would otherwise recalculate are served the remembered
    failure until an exponentially growing backoff elapses. Any successful calculation closes
    the breaker. Storage errors fail open: a broken cache backend makes this feature a no-op,
    never a query failure.
    """

    def __init__(self, cache_key: str, *, read_until: Optional[datetime] = None) -> None:
        self.key = f"query_failure:{cache_key}"
        self.read_until = read_until

    def retry_after(self, record: QueryFailureRecord) -> Optional[datetime]:
        """Return the retry deadline; None or a past deadline allows a retry."""
        return record.open_until

    def record_ttl(self, kind: FailureKind) -> timedelta:
        """How long a record of this kind stays stored after its last failure. A subclass whose retry_after()
        waits longer than this must also keep its records longer, because a deleted record allows a retry."""
        return RECORD_TTL

    def get_open(self) -> Optional[QueryFailureRecord]:
        """Return a failure still in cooldown, or None. Callers must also check record.forbids(budget)."""
        record = self._load()
        if record is not None:
            record = replace(record, open_until=self.retry_after(record))
        return record if record is not None and record.is_open else None

    def record_failure(
        self,
        kind: FailureKind,
        detail: str,
        budget: Budget = BUDGET_INTERACTIVE,
        *,
        cache_key: Optional[str] = None,
        query_scan: Optional[dict[str, Any]] = None,
    ) -> Optional[QueryFailureRecord]:
        """Count a deterministic failure. The detail is shown to users verbatim when the
        remembered failure is served, so callers must only ever pass user-safe copy."""
        policy = KIND_POLICIES.get(kind)
        if policy is None:
            # A caller bug, not a storage condition: surface it instead of failing open.
            raise ValueError(f"Unknown failure kind: {kind}")
        try:
            previous = self._load()
            failures = 1
            record_budget = budget
            if previous is not None and previous.kind == kind:
                failures = previous.consecutive_failures + 1
                if previous.budget == BUDGET_EXTENDED:
                    # Once the big-budget path has failed, a later small-budget failure must
                    # not narrow what the breaker forbids.
                    record_budget = BUDGET_EXTENDED
            now = datetime.now(UTC)
            open_until = None
            if failures >= policy.open_threshold:
                max_doublings = (policy.max_backoff // BASE_BACKOFF).bit_length()
                doublings = min(failures - policy.open_threshold, max_doublings)
                open_until = now + min(BASE_BACKOFF * 2**doublings, policy.max_backoff)
            record = QueryFailureRecord(
                kind=kind,
                # Capped so record size stays bounded no matter what copy a caller passes.
                detail=detail[:1000],
                consecutive_failures=failures,
                last_failed_at=now,
                open_until=open_until,
                budget=record_budget,
                cache_key=cache_key,
                query_scan=query_scan,
                read_until=self.read_until,
            )
            caches[QUERY_CACHE_ALIAS].set(self.key, self._serialize(record), self.record_ttl(kind).total_seconds())
            QUERY_FAILURE_CACHE_COUNTER.labels(action="opened" if open_until else "recorded", kind=kind).inc()
            return record
        except Exception:
            logger.exception("query_failure_cache_write_failed", key=self.key)
            return None

    def clear(self) -> None:
        try:
            if caches[QUERY_CACHE_ALIAS].delete(self.key):
                QUERY_FAILURE_CACHE_COUNTER.labels(action="cleared", kind="any").inc()
        except Exception:
            logger.exception("query_failure_cache_clear_failed", key=self.key)

    def _load(self) -> Optional[QueryFailureRecord]:
        try:
            data = caches[QUERY_CACHE_ALIAS].get(self.key)
            if not isinstance(data, dict):
                return None
            if data.get("kind") not in KIND_POLICIES:
                # A record written by a different code version (rolling deploy, rollback) must
                # read as "no record", never as an error.
                return None
            return QueryFailureRecord(
                kind=cast(FailureKind, data["kind"]),
                detail=data["detail"],
                consecutive_failures=data["consecutive_failures"],
                last_failed_at=datetime.fromisoformat(data["last_failed_at"]),
                open_until=datetime.fromisoformat(data["open_until"]) if data["open_until"] else None,
                budget=data.get("budget", BUDGET_INTERACTIVE),
                cache_key=data.get("cache_key"),
                query_scan=data.get("query_scan"),
                read_until=datetime.fromisoformat(data["read_until"]) if data.get("read_until") else None,
            )
        except Exception:
            logger.exception("query_failure_cache_read_failed", key=self.key)
            return None

    @staticmethod
    def _serialize(record: QueryFailureRecord) -> dict[str, Any]:
        return {
            "kind": record.kind,
            "detail": record.detail,
            "consecutive_failures": record.consecutive_failures,
            "last_failed_at": record.last_failed_at.isoformat(),
            "open_until": record.open_until.isoformat() if record.open_until else None,
            "budget": record.budget,
            "cache_key": record.cache_key,
            "query_scan": record.query_scan,
            "read_until": record.read_until.isoformat() if record.read_until else None,
        }


class WarmingQueryFailureCache(QueryFailureCache):
    """Make cache warming wait longer before retrying a recently failed query.

    We override retry_after() instead of record_failure() because warming and
    frontend requests share the stored failure history. Changing the deadline in
    record_failure() would also make frontend requests wait longer. This override
    applies the longer wait only when warming checks a failure, once the failure
    threshold is reached. It does not change the stored deadline.

    A successful frontend calculation for the same cache key clears the failure
    history for both paths, so warming can resume without the old cooldown.
    """

    def retry_after(self, record: QueryFailureRecord) -> Optional[datetime]:
        policy = KIND_POLICIES[record.kind]
        if record.consecutive_failures < policy.open_threshold:
            return None
        max_doublings = (policy.max_backoff // WARMING_BASE_BACKOFF).bit_length()
        doublings = min(record.consecutive_failures - policy.open_threshold, max_doublings)
        return record.last_failed_at + min(WARMING_BASE_BACKOFF * 2**doublings, policy.max_backoff)
