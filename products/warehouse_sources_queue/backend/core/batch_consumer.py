from __future__ import annotations

import sys
import time
import random
import signal
import asyncio
import contextlib
import faulthandler
from collections import defaultdict
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Any, Protocol, TypeVar
from uuid import uuid4

import psycopg
import structlog

from posthog.exceptions_capture import capture_exception
from posthog.temporal.common.errors import NonReportableError

from products.warehouse_sources_queue.backend.core.batch_phase import (
    BatchPhaseProgress,
    publish_phase_gauges,
    track_batch_phases,
)
from products.warehouse_sources_queue.backend.core.jobs_db import (
    INTERRUPTED_KEY,
    ExecutingAttempt,
    InterruptionHistory,
    PendingBatch,
)
from products.warehouse_sources_queue.backend.core.metrics import (
    DELTA_CONSUMER_METRICS,
    RECOVERY_SWEEP_OUTCOMES,
    ConsumerMetrics,
)

logger = structlog.get_logger(__name__)

T = TypeVar("T")

MAX_ATTEMPTS = 3
# Recovered shutdowns a batch may take on top of its retries. A deploy or a node drain stops
# every consumer pod in turn, so a slow batch can be cut off several times on a busy day.
# The cap still ends a batch that makes its consumer stop every time it runs.
MAX_INTERRUPTIONS = 10
POLL_INTERVAL_SECONDS = 2.0
RECOVERY_INTERVAL_SECONDS = 30.0
RETRY_BACKOFF_BASE_SECONDS = 15
HEARTBEAT_INTERVAL_SECONDS = 5.0
RECOVERY_GRACE_SECONDS = 300

# Reconcile sweep: catch runs whose queue batch failed but whose ExternalDataJob was left non-terminal.
RECONCILE_INTERVAL_SECONDS = 300.0
RECONCILE_GRACE_SECONDS = 120  # don't race a _fail_run that is still in flight
# After start, a pod without the queue-gauge slot retries every recovery tick for this long, so it
# takes the slot soon after the previous holder's lease lapses instead of at the next reconcile.
GAUGE_SLOT_WARMUP_SECONDS = RECONCILE_INTERVAL_SECONDS
RECONCILE_LOOKBACK_SECONDS = 24 * 60 * 60  # wide enough to catch jobs orphaned by consumer outages

SHUTDOWN_DRAIN_TIMEOUT_SECONDS = 30.0
SHUTDOWN_MARK_TIMEOUT_SECONDS = 5.0
GAUGE_SLOT_RELEASE_TIMEOUT_SECONDS = 3.0

# Cap on the jitter window between failed polls — flat retries make the whole
# fleet hammer a degraded queue DB in lockstep.
POLL_BACKOFF_MAX_SECONDS = 60.0

# Ceiling on the backoff exponent. A prolonged queue-DB outage drives the failure
# count into the thousands, and 2 ** (failures - 1) then overflows float when
# multiplied by the interval, before min() can clamp to POLL_BACKOFF_MAX_SECONDS.
# 2 ** 32 already dwarfs the cap for any real poll interval, so doubling past here
# only risks the overflow without changing the (already saturated) result.
POLL_BACKOFF_MAX_DOUBLINGS = 32

# Per-poll fetch cap multiplier: fetch at most (free slots x this) batches so a poll
# never leases far more groups than it can dispatch. Runs average ~2 batches per
# group (batch 0 + final), so x3 gives headroom for multi-batch runs without
# re-creating the over-claim problem.
BATCHES_PER_GROUP_FETCH_FACTOR = 3

# Attempts one queue-DB operation gets before its error escapes. Three is enough for the
# faults we see, because a pooler recycle kills one connection and a deadlock rolls back
# one statement. It also keeps a degraded queue DB from holding a poll or a sweep open for
# minutes, since the caller's own interval is the retry beyond this.
QUEUE_RETRY_MAX_ATTEMPTS = 3
QUEUE_RETRY_BASE_DELAY_SECONDS = 0.25
QUEUE_RETRY_MAX_DELAY_SECONDS = 2.0


# EAI_AGAIN ("Temporary failure in name resolution") means the resolver itself is
# briefly unavailable, not that the queue DB's hostname is invalid — the next
# connection attempt succeeds once resolution recovers. Self-healing, like the
# queue DB's own startup/failover connection refusals, so it shouldn't page anyone.
_DNS_RESOLUTION_TRANSIENT_MARKER = "temporary failure in name resolution"


def _is_dns_resolution_transient_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    return _DNS_RESOLUTION_TRANSIENT_MARKER in str(error).lower()


# Connect-time "server not ready" refusals: PostgreSQL rejects a new connection with SQLSTATE
# 57P03 while it is still coming up (starting up, replaying WAL after a crash — "the database
# system is in recovery mode" — or not yet at a consistent recovery point) or shutting down.
# All are transient: the queue DB begins accepting connections again within seconds, so this is
# a self-healing blip, not a bug to report. Mirrors the source-side `_is_server_starting_up_error`
# in sources/postgres/postgres.py, for the queue DB connection itself.
_SERVER_NOT_READY_ERROR_SUBSTRINGS = (
    "the database system is starting up",
    "the database system is not yet accepting connections",
    "the database system is in recovery mode",
    "the database system is shutting down",
)


def _is_server_not_ready_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(substring in message for substring in _SERVER_NOT_READY_ERROR_SUBSTRINGS)


# psycopg raises ConnectionTimeout only while *establishing* a connection, never mid-query. Every
# caller here reconnects to a queue DB it (or a sibling pod) was already talking to moments earlier,
# so a connect-time timeout is the queue DB being momentarily slow to accept, not a config problem —
# the same self-healing shape as the DNS and server-not-ready refusals above. Mirrors the source-side
# `_is_dropped_or_connect_timeout` in sources/postgres/postgres.py, which treats a connect timeout on
# its read/sync path the same way (as opposed to schema discovery, where a timeout usually means a
# now-unreachable host and is deliberately left to fail fast).
def _is_connect_timeout_error(error: BaseException) -> bool:
    return isinstance(error, psycopg.errors.ConnectionTimeout)


# SQLSTATE 57P01: the queue DB itself terminated the connection via an administrator
# command — a managed-Postgres failover, a maintenance restart, or an explicit
# pg_terminate_backend(). Same self-healing shape as the guards above: the connection
# is simply gone, _ensure_poll_conn/_ensure_recovery_conn redial on the next cycle, and
# the caller's existing retry/backoff already covers the gap.
def _is_admin_shutdown_error(error: BaseException) -> bool:
    return isinstance(error, psycopg.errors.AdminShutdown)


# SQLSTATE 42703/42P01: a column or table a sweep query references does not exist yet on the
# queue DB. The migration adding it and the code querying it ship in the same commit, but a
# worker can roll out ahead of the migration completing, so this is a self-healing race, not a
# bug — the sweep already retries every interval, and the query succeeds once the migration
# lands. Mirrors the schema-lag handling in posthog/tasks/alerts/utils.py and
# products/tasks/backend/task_auto_archive.py.
def _is_schema_lag_error(error: BaseException) -> bool:
    return isinstance(error, psycopg.errors.UndefinedColumn | psycopg.errors.UndefinedTable)


def _is_transient_connection_error(error: BaseException, conn: psycopg.AsyncConnection[Any]) -> bool:
    """Whether ``error`` is ``conn`` dying mid-query rather than a real bug.

    Mirrors ``_is_transient_queue_connection_drop`` in postgres_queue/consumer.py: a network
    blip, server-side cull, pgbouncer bounce, or (for a call made from ``_close``) the pod's
    own network path tearing down concurrently with its graceful shutdown all leave ``conn``
    closed or broken — the connection is gone, not the query wrong.
    """
    return isinstance(error, psycopg.OperationalError) and (conn.closed or conn.broken)


def _is_dead_group_connection_error(error: BaseException, conn: psycopg.AsyncConnection[Any]) -> bool:
    """Whether a heartbeat error means ``conn`` can never run another query.

    A pooler restart closes the socket, and psycopg then fails every later query on that
    connection with "the connection is closed", so a retry on it cannot succeed. A deadlock
    or a statement timeout leaves the connection usable, so those errors keep it.
    """
    if conn.closed or conn.broken:
        return True
    return (
        isinstance(error, psycopg.InterfaceError)
        or _is_connection_dropped_error(error)
        or _is_admin_shutdown_error(error)
        or _is_read_only_transaction_error(error)
    )


# How libpq and psycopg word a connection that died under an in-flight query. The queue DB
# sits behind a pooler, so a pool recycle, a failover, or a server-side backend cull leaves
# the socket gone mid-statement. Nothing committed, so redialing and re-running is enough.
_CONNECTION_DROPPED_MARKERS = (
    "server closed the connection unexpectedly",
    "consuming input failed",
    "connection is closed",
    "connection already closed",
    "ssl connection has been closed unexpectedly",
    "connection reset by peer",
    "server conn crashed",
)


def _is_connection_dropped_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    message = " ".join(str(arg) for arg in error.args).lower()
    return any(marker in message for marker in _CONNECTION_DROPPED_MARKERS)


# The pooler's `query_wait_timeout`: our query waited longer than the pool allows for a
# server connection and was cut loose before Postgres ever saw it. Nothing ran, so
# re-running it once the pool drains is safe. It arrives as ProtocolViolation (SQLSTATE
# 08P01), which is too broad to accept by class, because a genuine protocol violation is a
# driver bug that must keep reaching error tracking. Match the message instead, the same
# way posthog/temporal/common/db_errors.py does for the app DB.
_POOLER_QUERY_WAIT_TIMEOUT_MARKER = "query_wait_timeout"


def _is_pooler_query_wait_timeout_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.errors.ProtocolViolation):
        return False
    return _POOLER_QUERY_WAIT_TIMEOUT_MARKER in str(error).lower()


# pgbouncer's server_login_retry cooldown: a backend connect attempt failed, so pgbouncer
# caches the failure and hands it to every client asking for a connection until the cooldown
# elapses and it retries the backend itself. Self-heals without our retry doing anything
# special, so it's transient by construction, not a symptom of the underlying cause. Same
# ProtocolViolation (SQLSTATE 08P01) shape as the query_wait_timeout marker above, so matched
# the same way. Mirrors posthog/temporal/common/db_errors.py's identical marker for the app DB.
_POOLER_LOGIN_RETRY_CACHED_ERROR_MARKER = "server login has been failing, cached error"


def _is_pooler_login_retry_cached_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.errors.ProtocolViolation):
        return False
    return _POOLER_LOGIN_RETRY_CACHED_ERROR_MARKER in str(error).lower()


# asyncio's default executor (what ``loop.run_in_executor(None, ...)`` submits to -- psycopg
# uses it for DNS resolution while connecting) is shut down once the running event loop winds
# down. ``_unlock_group``'s retry-connect runs in a group task's ``finally`` block: that task
# can still be executing it after ``_close()``'s drain window elapsed and gave up waiting,
# because the task's own cancellation left the shared per-group connection mid-protocol and
# triggered the retry in the first place. By then the pod is already exiting, so there is
# nothing a redial could reach; the lease simply expires and a surviving pod reclaims it.
_EXECUTOR_SHUTDOWN_ERROR_MARKER = "cannot schedule new futures after shutdown"


def _is_executor_shutdown_error(error: BaseException) -> bool:
    return isinstance(error, RuntimeError) and _EXECUTOR_SHUTDOWN_ERROR_MARKER in str(error).lower()


# libpq's bare English "Connection refused": the TCP connect to the queue DB was refused outright
# because nothing is listening yet — a pod restarting during a deploy or failover, or a managed
# Postgres instance mid-failover before the new primary's listener comes up. The connect fails
# before any protocol handshake, so nothing was sent and nothing to roll back. Self-healing, like
# the other startup/failover shapes above: the listener comes back within seconds, so this
# shouldn't crash the consumer or page anyone. Distinct from the source-side postgres connector's
# treatment of the same bare wording (sources/postgres/postgres.py): that host/port is customer
# supplied, so a refusal there is a permanent misconfiguration rather than our own infra blipping.
_CONNECTION_REFUSED_ERROR_MARKER = "connection refused"


def _is_connection_refused_error(error: BaseException) -> bool:
    if not isinstance(error, psycopg.OperationalError):
        return False
    return _CONNECTION_REFUSED_ERROR_MARKER in str(error).lower()


# SQLSTATE 25006: a managed-Postgres failover promotes a standby and demotes the old
# primary to read-only before DNS or the pooler cut the client over to the new primary, so
# the socket stays open and accepts reads while every write is rejected. Unlike the
# connection-drop shapes above, the session itself is fine — redialing is still the fix,
# because the fresh connection resolves to the new primary once the cutover lands. Mirrors
# the app-DB handling of the same failover shape in
# products/warehouse_sources/backend/temporal/data_imports/workflow_activities/repartition_table.py.
def _is_read_only_transaction_error(error: BaseException) -> bool:
    return isinstance(error, psycopg.errors.ReadOnlySqlTransaction)


def _is_transient_queue_db_error(error: BaseException) -> bool:
    """Whether `error` is the queue DB being briefly unavailable rather than a bug.

    Every shape gathered here clears on its own within seconds and leaves the statement
    either unrun or rolled back, so redialing and re-running is both safe and sufficient.
    """
    return (
        _is_dns_resolution_transient_error(error)
        or _is_server_not_ready_error(error)
        or _is_connect_timeout_error(error)
        or _is_admin_shutdown_error(error)
        or _is_connection_dropped_error(error)
        or _is_pooler_query_wait_timeout_error(error)
        or _is_pooler_login_retry_cached_error(error)
        or _is_connection_refused_error(error)
        or _is_read_only_transaction_error(error)
    )


def _is_retryable_queue_db_error(error: BaseException) -> bool:
    """Transient connection failures plus deadlocks: the queue-DB errors a retry resolves.

    A deadlock means Postgres rolled our statement back so the other side could proceed.
    Every queue statement runs in autocommit, so nothing is half applied and re-running it
    is safe. Retrying does not paper over a lock-ordering bug either: an error that
    outlives the budget still reaches error tracking, which is how a remaining bad lock
    order stays visible.
    """
    return isinstance(error, psycopg.errors.DeadlockDetected) or _is_transient_queue_db_error(error)


def _queue_retry_delay(attempt: int) -> float:
    """Jittered exponential backoff between queue-DB attempts, so a fleet-wide blip
    does not turn into a fleet-wide retry in lockstep."""
    backoff = min(QUEUE_RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1), QUEUE_RETRY_MAX_DELAY_SECONDS)
    return backoff + random.uniform(0, QUEUE_RETRY_BASE_DELAY_SECONDS)


class OwnershipLostError(Exception):
    """Raised when the group lease for a (team_id, schema_id) is no longer held by this consumer."""


class CoalescingDeclined(Exception):
    """Raise from ``process_batches`` before any side effect when a set cannot be loaded as one write.

    The engine then loads the constituents one by one. Because nothing was written, the attempt is
    not spent; any other exception out of ``process_batches`` is, since the write may have landed."""


class PermanentBatchApplyError(Exception):
    """Raise from process_batch for errors retries cannot fix (unsupported batch
    kind, missing primary keys, malformed batch metadata). The consumer skips
    the waiting_retry cycle and fails the run on the first attempt — retrying a
    permanent error only delays the terminal state and burns sink throughput."""


@dataclass(frozen=False)  # mutable: tests reach into `consumer._config` to tweak knobs mid-run
class BatchConsumerConfig:
    """Tuning knobs for the batch consumer."""

    database_url: str
    max_concurrency: int = 16
    max_attempts: int = MAX_ATTEMPTS
    max_interruptions: int = MAX_INTERRUPTIONS
    poll_interval_seconds: float = POLL_INTERVAL_SECONDS
    poll_limit: int = 50
    health_port: int = 8080
    health_timeout_seconds: float = 60.0
    heartbeat_interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS
    recovery_interval_seconds: float = RECOVERY_INTERVAL_SECONDS
    retry_backoff_base_seconds: int = RETRY_BACKOFF_BASE_SECONDS
    recovery_grace_seconds: int | None = None
    # Group-lease validity window. Defaults to recovery_grace_seconds so lease
    # reclamation and the executing-status recovery sweep fire together.
    lease_ttl_seconds: int | None = None
    reconcile_interval_seconds: float = RECONCILE_INTERVAL_SECONDS
    reconcile_grace_seconds: int = RECONCILE_GRACE_SECONDS
    reconcile_lookback_seconds: int = RECONCILE_LOOKBACK_SECONDS
    reconcile_limit: int = 100
    # Ceilings on queue-DB operations. Without them a claim query or sweep that
    # degrades past "slow" into "never returns" silently wedges the consumer:
    # the awaiting task holds its slot forever, with no error and no log.
    connect_timeout_seconds: int = 10
    poll_timeout_seconds: float | None = 180.0
    sweep_timeout_seconds: float | None = 300.0
    # Added to each connection's client ceiling to form its server-side
    # statement_timeout, so an abandoned poll or sweep can't keep burning DB CPU.
    statement_timeout_margin_seconds: float = 30.0
    # When set, the consumer stops reporting itself healthy once any single batch
    # has been executing longer than this, so a wedged sink connection turns into
    # a liveness-probe restart instead of an indefinite, invisible stall.
    stuck_batch_timeout_seconds: float | None = None
    # Withhold liveness after this many consecutive failed polls: a pod that
    # cannot poll does no work but would otherwise pass liveness forever.
    poll_failure_liveness_threshold: int | None = 10
    # When set, all thread stacks are written to stderr once the heartbeat loop has not run for
    # this many seconds. faulthandler writes them from a C thread, so the dump also works when a
    # native call holds the GIL and every Python thread, logging included, is frozen.
    stall_dump_after_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.recovery_grace_seconds is None:
            self.recovery_grace_seconds = RECOVERY_GRACE_SECONDS
        if self.lease_ttl_seconds is None:
            self.lease_ttl_seconds = self.recovery_grace_seconds


class BatchConsumerAdapter(Protocol):
    """Sink-specific queue operations the shared engine drives.

    Contract notes:
    - ``fail_run`` MUST NOT raise: the engine calls it from error paths that must
      not crash the consumer. Isolate each internal step (queue write, app-DB
      write, lock release) and swallow-with-capture failures.
    - All other methods may raise; the engine isolates them per group/batch.
    """

    log_prefix: str
    executing_state: str
    succeeded_state: str
    waiting_retry_state: str
    # Whether each group task gets its own dedicated connection. Lease-based
    # adapters set True (lease ownership is token-based, any connection works).
    # Advisory-lock-based adapters set False (lock is session-scoped, must stay
    # on the poll connection that acquired it).
    per_group_connections: bool
    # True: a should_process_batch skip means "already done" — still record succeeded.
    # False: the adapter already wrote a terminal state; the engine must write nothing.
    record_skip_as_success: bool

    async def fetch_and_lock(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        limit: int,
        retry_backoff_base_seconds: int,
        owner_token: str,
        lease_ttl_seconds: int,
    ) -> list[PendingBatch]: ...

    async def unlock(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        batches: list[PendingBatch],
        owner_token: str,
        skip_locked: bool = False,
    ) -> None: ...

    async def release_all_owned(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        owner_token: str,
    ) -> None:
        """Release every group this consumer owns. Best-effort cleanup on graceful shutdown."""
        ...

    async def update_status(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        batch_id: str,
        job_state: str,
        attempt: int,
        error_response: dict[str, Any] | None = None,
        batch_created_at: datetime | None = None,
        expected_state_changed_at: datetime | None = None,
    ) -> None:
        """Write the batch's status. ``expected_state_changed_at`` arms a compare-and-swap
        where supported; a sink may signal a lost race by raising ``OwnershipLostError``."""
        ...

    async def fail_run(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        batch: PendingBatch,
        reason: str,
    ) -> None: ...

    async def verify_advisory_lock(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        team_id: int,
        schema_id: str,
        owner_token: str,
    ) -> bool: ...

    async def renew_lease(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        team_id: int,
        schema_id: str,
        owner_token: str,
        lease_ttl_seconds: int,
    ) -> bool: ...

    async def delete_expired_lease(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        team_id: int,
        schema_id: str,
    ) -> None:
        """Remove the group's lease iff already expired, fencing a resurrecting owner
        before the recovery sweep re-queues its batches. No-op for non-lease sinks."""
        ...

    async def get_stale_executing(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        grace_seconds: int,
        keep_locks: bool = False,
    ) -> list[PendingBatch]: ...

    async def mark_shutdown_interruptions(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        attempts: list[ExecutingAttempt],
    ) -> int:
        """Record that this consumer shut down while these attempts ran; returns the count marked.

        Must mark only an attempt that is still executing. A sink that cannot record this returns 0,
        and the recovery sweep then counts the attempt against the retry budget."""
        ...

    async def get_interruption_history(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        batch_id: str,
        attempt: int,
    ) -> InterruptionHistory: ...

    async def reconcile_failed_runs(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        grace_seconds: int,
        lookback_seconds: int,
        limit: int,
    ) -> None: ...

    async def observe_queue_gauges(self, conn: psycopg.AsyncConnection[Any]) -> bool:
        """Sample the queue-wide gauges if this pod holds the gauge slot; True means it does."""
        ...

    async def release_queue_gauges_slot(self, conn: psycopg.AsyncConnection[Any]) -> None:
        """Free the gauge slot if this pod holds it, so another pod can sample at once. Best-effort on shutdown."""
        ...

    async def should_process_batch(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        batch: PendingBatch,
    ) -> bool: ...

    def is_retryable_error(self, err: Exception) -> bool:
        """Whether a processing error can plausibly succeed on retry — deterministic
        data/config errors fail identically every attempt, so retrying only delays
        the run's terminal state."""
        ...

    def is_expected_user_error(self, err: Exception) -> bool:
        """Whether the failure is an expected upstream/customer condition rather than a bug in
        our pipeline (e.g. a source column whose type changed and no longer fits the stored
        type — only a reset and full re-sync resolves it). The run still fails with the error's
        actionable message, but the engine keeps these out of error tracking. Orthogonal to
        ``is_retryable_error``: an error can be both non-retryable and expected."""
        ...

    async def after_batch_processed(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        batch: PendingBatch,
    ) -> None: ...

    def coalesce_group(self, batches: list[PendingBatch]) -> list[list[PendingBatch]]:
        """Partition an ordered group into the sets the sink can load in one write.

        Consulted only when the engine was given ``process_batches``. A sink that never coalesces
        returns one singleton per batch. Order within and across sets must be the input order."""
        ...


class BatchConsumer:
    def __init__(
        self,
        config: BatchConsumerConfig,
        process_batch: ProcessBatchFn,
        adapter: BatchConsumerAdapter,
        health_reporter: Callable[[], None] | None = None,
        metrics: ConsumerMetrics | None = None,
        process_batches: ProcessBatchesFn | None = None,
    ) -> None:
        self._config = config
        self._process_batch = process_batch
        # Loads several consecutive batches in one write; None keeps every batch single.
        self._process_batches = process_batches
        self._adapter = adapter
        # Per-pod identity for group-lease ownership. A new token each start means
        # a restarted pod cannot accidentally renew a lease it abandoned pre-restart.
        self._owner_token = str(uuid4())
        self._health_reporter = health_reporter
        self._metrics = metrics or DELTA_CONSUMER_METRICS
        # Export every sweep outcome from pod start. Alerts read the after-shutdown series to know this build runs.
        for outcome in RECOVERY_SWEEP_OUTCOMES:
            self._metrics.recovery_sweeps_total.labels(outcome=outcome)
        self._shutdown = asyncio.Event()
        self._poll_conn: psycopg.AsyncConnection[Any] | None = None
        self._recovery_conn: psycopg.AsyncConnection[Any] | None = None
        self._poll_conn_lock = asyncio.Lock()
        self._recovery_conn_lock = asyncio.Lock()
        self._recovery_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._in_flight: dict[tuple[int, str], asyncio.Task[None]] = {}
        # The connection each group task uses for its lease and status writes. The batch
        # heartbeat replaces an entry when the old connection drops.
        self._group_conns: dict[tuple[int, str], psycopg.AsyncConnection[Any]] = {}
        # Monotonic stamp of the last reconcile sweep; runs inside the recovery loop so both share one connection.
        self._last_reconcile_monotonic = 0.0
        self._holds_gauge_slot = False
        self._gauge_warmup_deadline = 0.0
        # batch_id -> monotonic start, for the stuck-batch watchdog.
        self._inflight_started: dict[str, float] = {}
        self._inflight_progress: dict[str, BatchPhaseProgress] = {}
        # batch_id -> the attempt this consumer wrote as 'executing', for the shutdown marker.
        self._executing: dict[str, ExecutingAttempt] = {}
        self._last_stuck_log_monotonic = 0.0
        self._stack_dumped_batch_id: str | None = None
        # Consecutive failed polls, for the poll-failure liveness trip.
        self._consecutive_poll_failures = 0
        self._last_poll_failure_log_monotonic = 0.0

    @property
    def _lease_ttl_seconds(self) -> int:
        return self._config.lease_ttl_seconds or self._config.recovery_grace_seconds or RECOVERY_GRACE_SECONDS

    def _statement_timeout_ms(self, client_timeout_seconds: float | None) -> int | None:
        """Server-side statement_timeout backstop in milliseconds; None when the
        client ceiling is disabled (same "0 disables" contract)."""
        if not client_timeout_seconds:
            return None
        return int((client_timeout_seconds + self._config.statement_timeout_margin_seconds) * 1000)

    async def _connect(self, *, statement_timeout_seconds: float | None = None) -> psycopg.AsyncConnection[Any]:
        """Dial the queue DB, retrying a bounded number of times on a transient refusal.

        A connect timeout, a pooler that is draining, or a queue DB still coming up all
        clear within seconds, but every caller here turns one into something worse: a
        crashed startup, a group left undispatched with its lease held for the full TTL,
        or an error-tracking report for a blip that healed on its own.
        """
        for attempt in range(1, QUEUE_RETRY_MAX_ATTEMPTS + 1):
            try:
                return await self._connect_once(statement_timeout_seconds=statement_timeout_seconds)
            except Exception as error:
                if attempt == QUEUE_RETRY_MAX_ATTEMPTS or not _is_transient_queue_db_error(error):
                    raise
                logger.warning(
                    self._event("queue_db_connect_retrying"),
                    attempt=attempt,
                    error=str(error),
                )
                await self._wait_or_shutdown(_queue_retry_delay(attempt))
        raise AssertionError("unreachable: the last attempt either returns or re-raises")

    async def _connect_once(self, *, statement_timeout_seconds: float | None = None) -> psycopg.AsyncConnection[Any]:
        conn = await psycopg.AsyncConnection.connect(
            self._config.database_url,
            autocommit=True,
            connect_timeout=self._config.connect_timeout_seconds,
        )
        # The queue DB sits behind a transaction pooler, which can hand consecutive
        # statements on the same client connection to different backends. psycopg's default
        # prepare_threshold server-prepares a statement after 5 identical executions, and a
        # later Bind against that name can land on a backend that never saw the Parse,
        # raising "unable to bind ... cannot get parse message". Disabling it keeps every
        # statement unnamed, which the pooler always replays correctly. Same setting the
        # Redshift batch export uses for its own pooler/compatibility reasons.
        conn.prepare_threshold = None
        # Session-scoped SET, not a libpq startup option: PgBouncer rejects
        # statement_timeout inside the `options` startup parameter.
        timeout_ms = self._statement_timeout_ms(statement_timeout_seconds)
        try:
            if timeout_ms is not None:
                await conn.execute(f"SET statement_timeout = {timeout_ms}")
            # The queue statements are index probes that take milliseconds, but the planner
            # can price the claim query above jit_above_cost. JIT compilation then costs
            # more than the whole statement, on every poll.
            await conn.execute("SET jit = off")
        except psycopg.Error:
            await conn.close()
            raise
        return conn

    async def _connect_with_startup_retry(
        self, *, statement_timeout_seconds: float | None, event: str
    ) -> psycopg.AsyncConnection[Any]:
        """Dial the queue DB at startup, retrying a self-healing blip indefinitely.

        `_connect` only retries QUEUE_RETRY_MAX_ATTEMPTS times before raising -- enough for a
        blip mid-run, where the poll and recovery loops simply redial on the next cycle, but
        not for the queue DB still being unreachable the moment this process starts. Raising
        here crashes the whole consumer before `_poll_conn`/`_recovery_conn` even exist, for
        the same DNS, server-not-ready, connect-timeout, and admin-shutdown shapes the running
        consumer already treats as self-healing everywhere else.
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                return await self._connect(statement_timeout_seconds=statement_timeout_seconds)
            except Exception as error:
                if not _is_transient_queue_db_error(error):
                    raise
                logger.warning(self._event(event), attempt=attempt, error=str(error))
                await self._wait_or_shutdown(_queue_retry_delay(min(attempt, QUEUE_RETRY_MAX_ATTEMPTS)))
                if self._shutdown.is_set():
                    raise

    async def _drop_conn(self, attr: str) -> None:
        """Close and forget a connection after a timed-out operation.

        A cancelled psycopg operation can leave the connection mid-protocol;
        re-dialing on the next cycle is cheaper than reasoning about its state.
        """
        conn: psycopg.AsyncConnection[Any] | None = getattr(self, attr)
        setattr(self, attr, None)
        if conn is None:
            return
        try:
            await asyncio.wait_for(conn.close(), timeout=5.0)
        except Exception:
            pass

    async def _ensure_poll_conn(self) -> psycopg.AsyncConnection[Any]:
        """Return the poll connection, reconnecting if a failover/pgbouncer bounce dropped it."""
        if self._poll_conn is not None and not self._poll_conn.closed and not self._poll_conn.broken:
            return self._poll_conn
        async with self._poll_conn_lock:
            if self._poll_conn is None or self._poll_conn.closed or self._poll_conn.broken:
                logger.warning(self._event("queue_db_poll_connection_reconnecting"))
                self._poll_conn = await self._connect(statement_timeout_seconds=self._config.poll_timeout_seconds)
            return self._poll_conn

    async def _ensure_recovery_conn(self) -> psycopg.AsyncConnection[Any]:
        """Return the recovery/reconcile connection, reconnecting so a dropped one can't disable the sweeps forever."""
        if self._recovery_conn is not None and not self._recovery_conn.closed and not self._recovery_conn.broken:
            return self._recovery_conn
        async with self._recovery_conn_lock:
            if self._recovery_conn is None or self._recovery_conn.closed or self._recovery_conn.broken:
                logger.warning(self._event("queue_db_recovery_connection_reconnecting"))
                self._recovery_conn = await self._connect(statement_timeout_seconds=self._config.sweep_timeout_seconds)
            return self._recovery_conn

    async def _ensure_queue_conn(self, conn_attr: str) -> psycopg.AsyncConnection[Any]:
        """Return the named long-lived connection, redialing it if it died.

        Named rather than passed so it pairs with ``_drop_conn``, which already addresses
        these two connections by attribute.
        """
        return await (self._ensure_poll_conn() if conn_attr == "_poll_conn" else self._ensure_recovery_conn())

    async def _with_queue_conn(
        self,
        conn_attr: str,
        op_name: str,
        operation: Callable[[psycopg.AsyncConnection[Any]], Coroutine[Any, Any, T]],
        should_abort: Callable[[], bool] | None = None,
    ) -> T:
        """Run `operation` on the named connection, reconnecting and retrying on a blip.

        Covers the failures a long-lived pooled connection meets in normal operation: the
        socket dying under an in-flight query, the pooler timing the query out before it
        reached Postgres, and a deadlock against another pod. Without this a poll or a
        sweep skips a whole cycle over a fault that a redial fixes in a quarter of a second.

        The Django helper ``retry_on_db_connection_drop`` cannot stand in here: the queue
        lives in its own database reached over raw psycopg, so ``django.db.OperationalError``
        (an unrelated class) never matches, and its connection eviction would close app-DB
        connections rather than this one.

        ``should_abort``, when given, is checked before each retry. The caller's own
        ``asyncio.timeout`` fires its cancellation exactly once, and psycopg can turn that
        cancellation into a plain retryable-looking ``OperationalError`` ("consuming input
        failed: server closed the connection unexpectedly") instead of letting a
        ``TimeoutError`` propagate. Without this check a retry loop that swallows that error
        would redial and re-run with no further cancellation coming, burning up to
        ``QUEUE_RETRY_MAX_ATTEMPTS`` attempts and their backoff past a deadline that already
        expired. Passing the timeout context's own ``expired`` lets a retry still happen for
        a genuine transient error while the deadline stands, but stop the moment it is the
        deadline itself that produced the error.
        """
        for attempt in range(1, QUEUE_RETRY_MAX_ATTEMPTS + 1):
            try:
                conn = await self._ensure_queue_conn(conn_attr)
                return await operation(conn)
            except Exception as error:
                if _is_read_only_transaction_error(error):
                    # Drop the session also when this is the last attempt, because the next
                    # cycle would otherwise reuse a connection that is still on the read-only node.
                    await self._drop_conn(conn_attr)
                if (
                    attempt == QUEUE_RETRY_MAX_ATTEMPTS
                    or not _is_retryable_queue_db_error(error)
                    or (should_abort is not None and should_abort())
                ):
                    raise
                logger.warning(
                    self._event("queue_db_operation_retrying"),
                    operation=op_name,
                    attempt=attempt,
                    error=str(error),
                )
                if not isinstance(error, psycopg.errors.DeadlockDetected):
                    # A deadlock leaves the session usable. Every other shape here means the
                    # socket is gone or the pool refused it, so the next attempt must redial.
                    await self._drop_conn(conn_attr)
                await self._wait_or_shutdown(_queue_retry_delay(attempt))
        raise AssertionError("unreachable: the last attempt either returns or re-raises")

    def _report_queue_failure(self, event: str, error: Exception, **context: Any) -> None:
        """Log a queue-DB failure, reporting it only when it is not a self-healing blip.

        A dropped connection or a pooler wait timeout is expected traffic for a fleet of
        long-lived pollers: the work is picked up on the next cycle, and reporting each one
        buries the failures that do need a person. A degraded queue DB still surfaces
        through the poll-failure liveness trip and the queue-freshness gauge, which measure
        the outage rather than counting its exceptions.
        """
        if _is_transient_queue_db_error(error) or _is_executor_shutdown_error(error):
            logger.warning(event, error=str(error), **context)
            return
        logger.exception(event, **context)
        capture_exception(error)

    async def _wait_or_shutdown(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._shutdown.wait(), timeout=timeout)
        except TimeoutError:
            pass

    async def _handle_poll_timeout(self, poll_start: float) -> None:
        # error, not exception: the timeout is the designed recovery
        # path and its traceback carries no diagnostic value.
        logger.error(  # noqa: TRY400
            self._event("poll_timed_out"),
            timeout_seconds=self._config.poll_timeout_seconds,
            consecutive_failures=self._consecutive_poll_failures + 1,
        )
        self._note_poll_failure("timeout", duration=time.monotonic() - poll_start)
        await self._drop_conn("_poll_conn")
        await self._wait_or_shutdown(self._poll_retry_delay())

    async def run(self) -> None:
        self._install_signal_handlers()

        self._poll_conn = await self._connect_with_startup_retry(
            statement_timeout_seconds=self._config.poll_timeout_seconds,
            event="startup_poll_connect_retrying",
        )
        self._recovery_conn = await self._connect_with_startup_retry(
            statement_timeout_seconds=self._config.sweep_timeout_seconds,
            event="startup_recovery_connect_retrying",
        )

        logger.info(
            self._event("batch_consumer_started"),
            max_concurrency=self._config.max_concurrency,
            poll_interval=self._config.poll_interval_seconds,
            poll_limit=self._config.poll_limit,
            owner_token=self._owner_token,
            per_group_connections=self._adapter.per_group_connections,
        )

        try:
            # Liveness must be reporting before the startup sweep runs: the sweep
            # scans the whole queue and can outlast the health server's startup
            # grace window, and a pod liveness-killed mid-sweep can never boot.
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            self._gauge_warmup_deadline = time.monotonic() + GAUGE_SLOT_WARMUP_SECONDS
            await self._probe_queue_gauges()
            try:
                await self._recovery_sweep_with_timeout()
            except psycopg.OperationalError as e:
                # Mirrors _recovery_loop's handling of the same call: a queue DB that
                # isn't reachable yet on startup must not crash the consumer, since the
                # periodic recovery loop tolerates the identical failure once running.
                if _is_dns_resolution_transient_error(e):
                    logger.warning(self._event("startup_sweep_dns_unavailable"), error=str(e))
                elif _is_server_not_ready_error(e):
                    logger.warning(self._event("startup_sweep_db_starting_up"), error=str(e))
                elif _is_connect_timeout_error(e):
                    logger.warning(self._event("startup_sweep_connect_timeout"), error=str(e))
                elif _is_admin_shutdown_error(e):
                    logger.warning(self._event("startup_sweep_admin_shutdown"), error=str(e))
                else:
                    self._report_queue_failure(self._event("startup_sweep_error"), e)
            except Exception as e:
                if _is_schema_lag_error(e):
                    logger.warning(self._event("startup_sweep_schema_lag"), error=str(e))
                else:
                    self._report_queue_failure(self._event("startup_sweep_error"), e)
            self._recovery_task = asyncio.create_task(self._recovery_loop())

            while not self._shutdown.is_set():
                self._report_health()

                self._reap_finished_tasks()

                # Skip polling while shared-connection groups are in-flight to avoid concurrent _poll_conn access.
                if not self._adapter.per_group_connections and self._in_flight:
                    await self._wait_or_shutdown(self._config.poll_interval_seconds)
                    continue

                available = self._config.max_concurrency - len(self._in_flight)
                if available <= 0:
                    await self._wait_or_shutdown(self._config.poll_interval_seconds)
                    continue

                poll_start = time.monotonic()
                poll_timeout_ctx = asyncio.timeout(self._config.poll_timeout_seconds)
                try:
                    async with poll_timeout_ctx:
                        batches = await self._with_queue_conn(
                            "_poll_conn",
                            "fetch_and_lock",
                            partial(self._fetch_batches, available=available),
                            should_abort=poll_timeout_ctx.expired,
                        )
                    conn = await self._ensure_poll_conn()
                except TimeoutError:
                    await self._handle_poll_timeout(poll_start)
                    continue
                except psycopg.OperationalError as e:
                    if poll_timeout_ctx.expired():
                        # asyncio.timeout() cancels the in-flight query on expiry, but
                        # psycopg's async wait loop can catch that cancellation and
                        # re-raise it as a generic OperationalError ("consuming input
                        # failed: server closed the connection unexpectedly") instead
                        # of letting a bare TimeoutError propagate. Timeout.expired()
                        # reflects whether this context's own deadline fired regardless
                        # of the exception type, so this is still the designed timeout
                        # path above, not a real queue-DB outage.
                        await self._handle_poll_timeout(poll_start)
                        continue
                    if _is_dns_resolution_transient_error(e):
                        logger.warning(self._event("poll_failed_queue_db_dns_unavailable"), error=str(e))
                    elif _is_server_not_ready_error(e):
                        logger.warning(self._event("poll_failed_queue_db_starting_up"), error=str(e))
                    elif _is_connect_timeout_error(e):
                        logger.warning(self._event("poll_failed_queue_db_connect_timeout"), error=str(e))
                    elif _is_admin_shutdown_error(e):
                        logger.warning(self._event("poll_failed_queue_db_admin_shutdown"), error=str(e))
                    else:
                        self._report_queue_failure(self._event("poll_failed_queue_db_unreachable"), e)
                    self._note_poll_failure("db_unreachable", duration=time.monotonic() - poll_start)
                    await self._wait_or_shutdown(self._poll_retry_delay())
                    continue
                except Exception as e:
                    # Mirrors the trailing fallback in _recovery_loop and the startup sweep: not
                    # every queue-DB failure (e.g. ReadOnlySqlTransaction from a failover) is an
                    # OperationalError, so a bare except on that class alone would let it escape
                    # this loop uncaught and crash the whole consumer instead of waiting out the
                    # blip like every other transient shape here does.
                    if _is_schema_lag_error(e):
                        logger.warning(self._event("poll_failed_queue_db_schema_lag"), error=str(e))
                    else:
                        self._report_queue_failure(self._event("poll_failed_queue_db_unreachable"), e)
                    self._note_poll_failure("db_unreachable", duration=time.monotonic() - poll_start)
                    await self._wait_or_shutdown(self._poll_retry_delay())
                    continue
                self._consecutive_poll_failures = 0
                poll_duration = time.monotonic() - poll_start
                self._metrics.poll_duration_seconds.observe(poll_duration)
                self._metrics.poll_batches_fetched.observe(len(batches))
                if poll_duration > self._lease_ttl_seconds / 2:
                    # Leases are claimed at query start, so a poll this slow hands
                    # groups over with most of their TTL already burned — the
                    # leading indicator of fetch-expire-refetch churn fleet-wide.
                    logger.warning(
                        self._event("poll_duration_approaching_lease_ttl"),
                        poll_duration_seconds=round(poll_duration, 3),
                        lease_ttl_seconds=self._lease_ttl_seconds,
                    )

                if not batches:
                    await self._wait_or_shutdown(self._config.poll_interval_seconds)
                    continue

                await self._dispatch_groups(conn, batches)

                await self._wait_or_shutdown(self._config.poll_interval_seconds)
        finally:
            await self._close()

    async def _fetch_batches(self, conn: psycopg.AsyncConnection[Any], *, available: int) -> list[PendingBatch]:
        """Claim the next batches to process. ``available`` is the number of free
        group slots; subclasses may use it to bound how many groups they claim."""
        return await self._adapter.fetch_and_lock(
            conn,
            limit=self._fetch_limit(available),
            retry_backoff_base_seconds=self._config.retry_backoff_base_seconds,
            owner_token=self._owner_token,
            lease_ttl_seconds=self._lease_ttl_seconds,
        )

    def _fetch_limit(self, available: int) -> int:
        """Cap the poll fetch so we never lease far more groups than we have free slots to run.

        ``fetch_and_lock`` claims a lease for every group it returns, and a
        leased-but-undispatched group is dark to the whole fleet until its TTL
        expires.
        """
        return min(self._config.poll_limit, available * BATCHES_PER_GROUP_FETCH_FACTOR)

    async def _dispatch_groups(self, conn: psycopg.AsyncConnection[Any], batches: list[PendingBatch]) -> None:
        """Start a group task per fetched group, up to ``max_concurrency``; release the rest.

        Groups the poll leased but we cannot dispatch are unlocked immediately —
        holding their leases would leave them unclaimable fleet-wide until the
        lease TTL expires. Groups already in flight keep their (just renewed) leases.
        """
        groups = _group_by_key(batches)

        logger.debug(
            self._event("poll_returned"),
            batch_count=len(batches),
            group_count=len(groups),
        )

        undispatched: list[PendingBatch] = []
        for key, group_batches in groups.items():
            if key in self._in_flight:
                continue
            if len(self._in_flight) >= self._config.max_concurrency:
                undispatched.extend(group_batches)
                continue
            task = asyncio.create_task(self._process_group_tracked(key, group_batches))
            self._in_flight[key] = task
            self._metrics.active_groups.inc()

        if undispatched:
            logger.info(
                self._event("released_undispatched_groups"),
                batch_count=len(undispatched),
            )
            try:
                # Best effort: a lease row locked elsewhere expires after its TTL, so waiting on it
                # only risks the poll connection's statement timeout.
                await self._adapter.unlock(conn, batches=undispatched, owner_token=self._owner_token, skip_locked=True)
            except Exception as e:
                self._report_queue_failure(self._event("release_undispatched_failed"), e)

    def _reap_finished_tasks(self) -> None:
        """Remove completed group tasks from the in-flight registry."""
        finished = [key for key, task in self._in_flight.items() if task.done()]
        for key in finished:
            self._in_flight.pop(key)
            self._metrics.active_groups.dec()

    async def _process_group_tracked(self, key: tuple[int, str], batches: list[PendingBatch]) -> None:
        """Wrapper that ensures the group task never propagates exceptions to the event loop."""
        try:
            await self._process_group(key, batches)
        except Exception as e:
            self._report_queue_failure(
                self._event("process_group_unhandled_error"),
                e,
                team_id=key[0],
                schema_id=key[1],
            )

    async def _process_group(self, key: tuple[int, str], batches: list[PendingBatch]) -> None:
        team_id, schema_id = key
        owns_conn = self._adapter.per_group_connections
        group_conn: psycopg.AsyncConnection[Any] | None = None
        try:
            if owns_conn:
                group_conn = await self._connect()
                self._group_conns[key] = group_conn
            else:
                group_conn = self._poll_conn
                assert group_conn is not None

            # The lease was claimed when the poll query started; a slow poll can
            # burn most of its TTL before the group task runs. Re-up it here so
            # processing starts with a full window instead of expiring mid-batch
            # and churning the group to another pod.
            renewed = await self._adapter.renew_lease(
                group_conn,
                team_id=team_id,
                schema_id=schema_id,
                owner_token=self._owner_token,
                lease_ttl_seconds=self._lease_ttl_seconds,
            )
            if not renewed:
                logger.warning(
                    self._event("lease_lost_before_dispatch"),
                    team_id=team_id,
                    schema_id=schema_id,
                )
                return

            sets = self._coalesce(batches)
            processed = 0
            for batch_set in sets:
                batch = batch_set[0]
                if self._shutdown.is_set():
                    logger.info(
                        self._event("shutdown_mid_group"),
                        team_id=team_id,
                        schema_id=schema_id,
                        remaining=len(batches) - processed,
                    )
                    break
                try:
                    if len(batch_set) == 1:
                        succeeded = await self._process_single(batch, lock_conn=group_conn)
                    else:
                        succeeded = await self._process_set(batch_set, lock_conn=group_conn)
                except OwnershipLostError:
                    logger.warning(
                        self._event("ownership_lost_abandoning_group"),
                        team_id=team_id,
                        schema_id=schema_id,
                    )
                    break
                except Exception as e:
                    logger.exception(
                        self._event("process_single_unhandled_error"),
                        team_id=team_id,
                        external_data_schema_id=schema_id,
                        batch_id=batch.id,
                        batch_index=batch.batch_index,
                    )
                    capture_exception(e)
                    succeeded = False
                processed += len(batch_set)
                if not succeeded:
                    logger.info(
                        self._event("group_halted_by_non_success"),
                        team_id=team_id,
                        schema_id=schema_id,
                        run_uuid=batch.run_uuid,
                        remaining=len(batches) - processed,
                    )
                    break
        finally:
            if owns_conn:
                group_conn = self._group_conns.pop(key, group_conn)
            await self._unlock_group(group_conn, batches, team_id=team_id, schema_id=schema_id)
            if owns_conn and group_conn is not None:
                try:
                    await group_conn.close()
                except Exception:
                    pass

    async def _unlock_group(
        self,
        group_conn: psycopg.AsyncConnection[Any] | None,
        batches: list[PendingBatch],
        *,
        team_id: int,
        schema_id: str,
    ) -> None:
        """Release the group's claim after processing. ``group_conn`` is None when
        opening the per-group connection failed before processing started."""
        if group_conn is None:
            return
        try:
            await self._adapter.unlock(group_conn, batches=batches, owner_token=self._owner_token)
            return
        except psycopg.OperationalError as e:
            if not self._adapter.per_group_connections:
                # Advisory-lock adapters release on the session that acquired the lock;
                # a fresh connection wouldn't hold it, so there's nothing to retry with.
                self._log_unlock_failure(e, team_id=team_id, schema_id=schema_id)
                return
        except Exception as e:
            self._log_unlock_failure(e, team_id=team_id, schema_id=schema_id)
            return

        # The batch heartbeat shares this per-group connection with the batch loop and
        # can be cancelled mid-query when the group task itself is cancelled (e.g. shutdown
        # draining a batch stuck deep in the sink write) — a psycopg command cancelled
        # mid-flight leaves the connection unable to accept another ("another command is
        # already in progress"), the same class of issue _drop_conn guards against for the
        # poll/recovery connections. The lease release isn't session-scoped, so retrying once
        # on a fresh connection is safe, and cheap since this runs once per group, not per batch.
        try:
            retry_conn = await self._connect()
        except Exception as e:
            self._log_unlock_failure(e, team_id=team_id, schema_id=schema_id)
            return
        try:
            await self._adapter.unlock(retry_conn, batches=batches, owner_token=self._owner_token)
        except Exception as e:
            self._log_unlock_failure(e, team_id=team_id, schema_id=schema_id)
        finally:
            try:
                await retry_conn.close()
            except Exception:
                pass

    def _log_unlock_failure(self, error: Exception, *, team_id: int, schema_id: str) -> None:
        self._report_queue_failure(
            self._event("unlock_for_batches_failed"),
            error,
            team_id=team_id,
            external_data_schema_id=schema_id,
        )

    async def _get_status_conn(self, lock_conn: psycopg.AsyncConnection[Any] | None) -> psycopg.AsyncConnection[Any]:
        """Return the connection to use for status writes, preferring the lock session."""
        if lock_conn is not None:
            if lock_conn.closed or lock_conn.broken:
                raise OwnershipLostError("lock session is dead")
            return lock_conn
        return await self._ensure_poll_conn()

    async def _verify_ownership(self, lock_conn: psycopg.AsyncConnection[Any] | None, batch: PendingBatch) -> None:
        """Raise OwnershipLostError if this consumer no longer holds the group lease.

        A pure fail-closed verify: it never extends the lease. Used post-process
        and pre-commit, where an expired lease must stop the write rather than
        revive it. The batch-*entry* check is ``_renew_ownership`` instead.
        """
        if lock_conn is None:
            return
        try:
            owns = await self._adapter.verify_advisory_lock(
                lock_conn, team_id=batch.team_id, schema_id=batch.schema_id, owner_token=self._owner_token
            )
        except Exception as e:
            raise OwnershipLostError("lease verification query failed") from e
        if not owns:
            raise OwnershipLostError(f"group lease lost for ({batch.team_id}, {batch.schema_id})")

    async def _renew_ownership(self, lock_conn: psycopg.AsyncConnection[Any] | None, batch: PendingBatch) -> None:
        """Renew the group lease at batch entry, doubling as the ownership check.

        Without this, a group of many batches each shorter than the heartbeat's
        first tick (grace/3) renews only once — at group dispatch — because the
        per-batch heartbeat is cancelled before it ever fires. The lease then
        expires at cumulative TTL mid-group and the group is abandoned
        (OwnershipLostError) even though this pod is healthily draining it;
        the abandoned backlog then churns between pods at ~50% duty cycle.
        Renewing on entry keeps the lease alive for as long as we keep
        processing. ``renew_lease`` extends a lease that is still live *and*
        still ours, so it never resurrects one that lapsed (the recovery sweep
        may already have re-queued the group) and never steals one another pod
        reclaimed — both raise. Must run before the executing-status write; the
        post-process and pre-commit checks stay pure fail-closed verifies
        (``_verify_ownership``).
        """
        if lock_conn is None:
            return
        try:
            renewed = await self._adapter.renew_lease(
                lock_conn,
                team_id=batch.team_id,
                schema_id=batch.schema_id,
                owner_token=self._owner_token,
                lease_ttl_seconds=self._lease_ttl_seconds,
            )
        except Exception as e:
            raise OwnershipLostError("lease renewal query failed") from e
        if not renewed:
            raise OwnershipLostError(f"group lease lost for ({batch.team_id}, {batch.schema_id})")

    def _current_lock_conn(
        self, batch: PendingBatch, lock_conn: psycopg.AsyncConnection[Any] | None
    ) -> psycopg.AsyncConnection[Any] | None:
        """Return the group's live connection, which the batch heartbeat can swap in for ``lock_conn``."""
        if lock_conn is None:
            return None
        return self._group_conns.get(_group_key(batch), lock_conn)

    async def _reconnect_group_conn(
        self, batch: PendingBatch, dead_conn: psycopg.AsyncConnection[Any], error: Exception
    ) -> psycopg.AsyncConnection[Any] | None:
        """Open a new group connection in place of ``dead_conn``. Returns None when the dial fails.

        The group lease is a row that holds the owner token, not a session lock, so the new
        connection does not lose ownership. The caller renews the lease on it, and
        ``renew_lease`` extends only a lease that is still live and still ours. A lease that
        expired while the connection was down stays lost, so a reconnect cannot take back a
        batch that the recovery sweep has queued again.
        """
        try:
            new_conn = await self._connect()
        except Exception as connect_error:
            self._metrics.heartbeat_reconnect_failures_total.inc()
            logger.warning(
                self._event("batch_heartbeat_reconnect_failed"),
                batch_id=batch.id,
                team_id=batch.team_id,
                external_data_schema_id=batch.schema_id,
                error=str(connect_error),
            )
            return None
        self._group_conns[_group_key(batch)] = new_conn
        self._metrics.heartbeat_reconnects_total.inc()
        logger.warning(
            self._event("batch_heartbeat_reconnected"),
            batch_id=batch.id,
            team_id=batch.team_id,
            external_data_schema_id=batch.schema_id,
            error=str(error),
        )
        try:
            await asyncio.wait_for(dead_conn.close(), timeout=5.0)
        except Exception:
            pass
        return new_conn

    def _coalesce(self, batches: list[PendingBatch]) -> list[list[PendingBatch]]:
        if self._process_batches is None:
            return [[batch] for batch in batches]
        return self._adapter.coalesce_group(batches)

    async def _batch_heartbeat(
        self,
        lock_conn: psycopg.AsyncConnection[Any],
        batch: PendingBatch,
        attempt: int,
    ) -> None:
        await self._set_heartbeat(lock_conn, [batch], {batch.id: attempt})

    async def _set_heartbeat(
        self,
        lock_conn: psycopg.AsyncConnection[Any],
        batches: list[PendingBatch],
        attempts: dict[str, int],
    ) -> None:
        """Renew the group lease and re-insert EXECUTING status periodically to prevent premature recovery.

        Renewing the lease and refreshing the executing-status grace window on
        the same cadence keeps the two reclaim signals consistent: a pod that
        stops heartbeating loses its lease and ages out of the grace window at
        the same time. ``renew_lease`` returning False means ownership is gone
        for good (reclaimed, sweep-deleted, or expired — expiry is terminal), so
        we stop heartbeating immediately; the pre-success ownership check then
        abandons the in-flight batch instead of writing ``succeeded``.

        A coalesced set shares one lease and refreshes every constituent's row.

        When the group connection drops, the heartbeat opens a new one, renews the
        lease on it once, and publishes it in ``_group_conns``. The batch loop then
        does its post-process writes on the new connection, not on the dead one.
        """
        batch = batches[0]
        interval = max((self._config.recovery_grace_seconds or RECOVERY_GRACE_SECONDS) / 3, 10.0)
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = await self._renew_heartbeat_lease(lock_conn, batch)
            except Exception as e:
                if not (self._adapter.per_group_connections and _is_dead_group_connection_error(e, lock_conn)):
                    # A transient blip (pgbouncer bounce, network hiccup) must not
                    # end the heartbeat for the rest of a long batch: with renewals
                    # stopped, the lease expires and the executing row ages past
                    # grace while the owner is still healthily applying — inviting
                    # a concurrent re-claim of a batch that is mid-write. Log and
                    # try again next tick on the same connection.
                    logger.warning(
                        self._event("batch_heartbeat_renewal_failed"),
                        batch_id=batch.id,
                        team_id=batch.team_id,
                        external_data_schema_id=batch.schema_id,
                        error=str(e),
                    )
                    continue
                # A dropped connection fails every later query, so the heartbeat needs a new
                # one. Advisory-lock adapters skip this branch because their lock belongs to
                # the old session, and a new session would not hold it.
                replacement = await self._reconnect_group_conn(batch, lock_conn, e)
                if replacement is None:
                    continue
                lock_conn = replacement
                try:
                    renewed = await self._renew_heartbeat_lease(lock_conn, batch)
                except Exception as retry_error:
                    self._metrics.heartbeat_reconnect_failures_total.inc()
                    logger.warning(
                        self._event("batch_heartbeat_renewal_failed"),
                        batch_id=batch.id,
                        team_id=batch.team_id,
                        external_data_schema_id=batch.schema_id,
                        error=str(retry_error),
                        after_reconnect=True,
                    )
                    continue
            if not renewed:
                # Ownership is gone (reclaimed or expired) — never transient: stop
                # heartbeating so the per-batch ownership checks fence the apply.
                logger.warning(
                    self._event("batch_heartbeat_lease_lost"),
                    batch_id=batch.id,
                    team_id=batch.team_id,
                    external_data_schema_id=batch.schema_id,
                )
                return
            for member in batches:
                try:
                    await self._adapter.update_status(
                        lock_conn,
                        batch_id=member.id,
                        job_state=self._adapter.executing_state,
                        attempt=attempts[member.id],
                        batch_created_at=member.created_at,
                    )
                except Exception as e:
                    logger.warning(
                        self._event("batch_heartbeat_status_refresh_failed"),
                        batch_id=member.id,
                        team_id=member.team_id,
                        external_data_schema_id=member.schema_id,
                        error=str(e),
                    )

    async def _renew_heartbeat_lease(self, lock_conn: psycopg.AsyncConnection[Any], batch: PendingBatch) -> bool:
        return await self._adapter.renew_lease(
            lock_conn,
            team_id=batch.team_id,
            schema_id=batch.schema_id,
            owner_token=self._owner_token,
            lease_ttl_seconds=self._lease_ttl_seconds,
        )

    @contextlib.contextmanager
    def _batch_log_context(self, batch: PendingBatch, attempt: int) -> Iterator[None]:
        """Bind structlog contextvars so every downstream log line (including loader calls)
        routes to log_entries under the right schema/workflow before any logger fires."""
        workflow_id = batch.metadata.get("workflow_id") or ""
        workflow_run_id = batch.metadata.get("workflow_run_id") or ""
        workflow_type = "cdc-extraction" if workflow_id.startswith("cdc-extraction-") else "external-data-job"

        bound_keys = (
            "team_id",
            "external_data_schema_id",
            "external_data_source_id",
            "external_data_job_id",
            "run_uuid",
            "batch_id",
            "resource_name",
            "workflow_type",
            "workflow_id",
            "workflow_run_id",
            "log_source_id",
            "attempt",
        )
        structlog.contextvars.bind_contextvars(
            team_id=batch.team_id,
            external_data_schema_id=batch.schema_id,
            external_data_source_id=batch.source_id,
            external_data_job_id=batch.job_id,
            run_uuid=batch.run_uuid,
            batch_id=batch.id,
            resource_name=batch.resource_name,
            workflow_type=workflow_type,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            log_source_id=batch.schema_id,
            attempt=attempt,
        )
        self._inflight_started[batch.id] = time.monotonic()
        try:
            with track_batch_phases() as progress:
                self._inflight_progress[batch.id] = progress
                yield
        finally:
            self._inflight_started.pop(batch.id, None)
            self._inflight_progress.pop(batch.id, None)
            structlog.contextvars.unbind_contextvars(*bound_keys)

    async def _process_single(self, batch: PendingBatch, lock_conn: psycopg.AsyncConnection[Any] | None = None) -> bool:
        """Bind per-batch log context, then process. Returns True only on success."""
        attempt = batch.latest_attempt + 1
        lock_conn = self._current_lock_conn(batch, lock_conn)
        with self._batch_log_context(batch, attempt):
            # Renew-or-abandon at entry (not a pure verify): re-ups the lease on
            # every batch so a long run of short batches can't expire it at
            # cumulative TTL and get abandoned mid-group. The pre-commit check in
            # _process_single_inner stays a fail-closed verify.
            await self._renew_ownership(lock_conn, batch)
            return await self._process_single_inner(batch, attempt, lock_conn)

    async def _process_set(self, batches: list[PendingBatch], lock_conn: psycopg.AsyncConnection[Any] | None) -> bool:
        """Load several consecutive batches, of one run or of consecutive runs, as one write.
        Returns True only on success.

        Every constituent gets the same status transitions a single batch would, so recovery,
        the claim gates and the reconcile sweeps see nothing new. Anything that stops the set
        from loading as one falls back to the constituents one by one: a sink that declines
        before writing hands them over as they are, and a failure after that hands them over
        as redeliveries, so the single-batch idempotency check looks for the write the set
        may have committed.
        """
        assert self._process_batches is not None
        head = batches[0]
        lock_conn = self._current_lock_conn(head, lock_conn)
        attempts = {batch.id: batch.latest_attempt + 1 for batch in batches}
        run_uuids = list(dict.fromkeys(batch.run_uuid for batch in batches))
        row_count = sum(batch.row_count for batch in batches)
        byte_size = sum(batch.byte_size for batch in batches)
        if any(attempt > self._config.max_attempts for attempt in attempts.values()):
            return await self._process_singly(batches, lock_conn, spent_attempt=False)

        with self._batch_log_context(head, attempts[head.id]):
            await self._renew_ownership(lock_conn, head)
            status_conn = await self._get_status_conn(lock_conn)

            for batch in batches:
                if not await self._adapter.should_process_batch(status_conn, batch=batch):
                    return await self._process_singly(batches, lock_conn, spent_attempt=False)

            logger.info(
                self._event("batch_set_picked_up"),
                batch_ids=[batch.id for batch in batches],
                run_uuid=head.run_uuid,
                run_uuids=run_uuids,
                batch_indexes=[batch.batch_index for batch in batches],
                batch_count=len(batches),
                row_count=row_count,
                byte_size=byte_size,
                is_final_batch=batches[-1].is_final_batch,
                resource_name=head.resource_name,
            )
            if await self._stop_for_shutdown(status_conn, batches, {}):
                return False
            heartbeat_task: asyncio.Task[None] | None = None
            start = time.monotonic()
            try:
                for batch in batches:
                    await self._adapter.update_status(
                        status_conn,
                        batch_id=batch.id,
                        job_state=self._adapter.executing_state,
                        attempt=attempts[batch.id],
                        batch_created_at=batch.created_at,
                    )
                    self._track_executing(batch, attempts[batch.id])
                if await self._stop_for_shutdown(status_conn, batches, attempts):
                    return False
                if lock_conn is not None:
                    heartbeat_task = asyncio.create_task(self._set_heartbeat(lock_conn, batches, attempts))
                try:
                    await self._process_batches(batches)
                except CoalescingDeclined as declined:
                    await self._stop_heartbeat(heartbeat_task)
                    heartbeat_task = None
                    logger.info(self._event("batch_set_declined"), run_uuid=head.run_uuid, reason=str(declined))
                    return await self._process_singly(batches, lock_conn, spent_attempt=False)
                except OwnershipLostError:
                    raise
                except Exception as err:
                    await self._stop_heartbeat(heartbeat_task)
                    heartbeat_task = None
                    logger.warning(
                        self._event("batch_set_failed_loading_singly"),
                        run_uuid=head.run_uuid,
                        run_uuids=run_uuids,
                        batch_indexes=[batch.batch_index for batch in batches],
                        error=str(err),
                        error_type=type(err).__name__,
                    )
                    self._metrics.coalesced_sets_total.labels(outcome="failed").inc()
                    return await self._process_singly(batches, lock_conn, spent_attempt=True)

                await self._stop_heartbeat(heartbeat_task)
                heartbeat_task = None
                lock_conn = self._current_lock_conn(head, lock_conn)
                if lock_conn is not None:
                    status_conn = lock_conn

                try:
                    for batch in batches:
                        await self._adapter.after_batch_processed(status_conn, batch=batch)

                    duration = time.monotonic() - start
                    self._metrics.batch_processing_duration_seconds.observe(duration)

                    await self._verify_ownership(lock_conn, head)
                    for batch in batches:
                        await self._adapter.update_status(
                            status_conn,
                            batch_id=batch.id,
                            job_state=self._adapter.succeeded_state,
                            attempt=attempts[batch.id],
                            batch_created_at=batch.created_at,
                        )
                        self._metrics.batches_processed_total.labels(status="success").inc()
                    self._metrics.coalesced_sets_total.labels(outcome="success").inc()
                    self._metrics.coalesced_set_batches.observe(len(batches))
                    self._metrics.coalesced_set_runs.observe(len(run_uuids))
                    self._metrics.coalesced_set_rows.observe(row_count)
                    logger.info(
                        self._event("batch_set_processed_ok"),
                        run_uuid=head.run_uuid,
                        run_uuids=run_uuids,
                        batch_indexes=[batch.batch_index for batch in batches],
                        batch_count=len(batches),
                        row_count=row_count,
                        byte_size=byte_size,
                        is_final_batch=batches[-1].is_final_batch,
                        duration_seconds=round(duration, 3),
                    )
                    return True
                except OwnershipLostError:
                    raise
                except Exception as err:
                    # The set's write already landed (process_batches returned), so only the
                    # post-write bookkeeping failed — e.g. a dropped queue-DB connection while
                    # marking a member succeeded. Falling back to the single-batch path, the same
                    # way a load failure above does, routes the error through
                    # _handle_batch_failure's retryable/transient classification instead of
                    # letting it bubble to the group handler as an unconditional capture_exception.
                    logger.warning(
                        self._event("batch_set_failed_post_processing"),
                        run_uuid=head.run_uuid,
                        run_uuids=run_uuids,
                        error=str(err),
                        error_type=type(err).__name__,
                    )
                    return await self._process_singly(batches, lock_conn, spent_attempt=True)
            finally:
                await self._stop_heartbeat(heartbeat_task)
                for batch in batches:
                    self._executing.pop(batch.id, None)

    async def _process_singly(
        self, batches: list[PendingBatch], lock_conn: psycopg.AsyncConnection[Any] | None, *, spent_attempt: bool
    ) -> bool:
        """Load the constituents of a set one by one, stopping at the first that does not succeed."""
        for batch in batches:
            if spent_attempt:
                # The set's attempt wrote executing rows and may have committed, so each constituent
                # is now a redelivery: its status rows advance and its idempotency check scans history.
                batch = replace(batch, latest_attempt=batch.latest_attempt + 1)
            if not await self._process_single(batch, lock_conn=lock_conn):
                return False
        return True

    @staticmethod
    async def _stop_heartbeat(heartbeat_task: asyncio.Task[None] | None) -> None:
        if heartbeat_task is None:
            return
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass

    async def _process_single_inner(
        self,
        batch: PendingBatch,
        attempt: int,
        lock_conn: psycopg.AsyncConnection[Any] | None = None,
    ) -> bool:
        status_conn = await self._get_status_conn(lock_conn)

        if attempt > self._config.max_attempts:
            spent, retries_used = await self._retry_budget_spent(
                status_conn, batch, attempt, limit=self._config.max_attempts + 1
            )
            if spent:
                logger.error(
                    self._event("batch_max_retries_exceeded"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                    attempt=attempt,
                    retries_used=retries_used,
                )
                await self._verify_ownership(lock_conn, batch)
                await self._fail_run(batch, reason=f"max retries exceeded (attempt {attempt})", conn=lock_conn)
                return False

        logger.info(
            self._event("batch_picked_up"),
            batch_id=batch.id,
            run_uuid=batch.run_uuid,
            batch_index=batch.batch_index,
            is_final_batch=batch.is_final_batch,
            attempt=attempt,
            resource_name=batch.resource_name,
        )

        heartbeat_task: asyncio.Task[None] | None = None
        try:
            start = time.monotonic()
            # Before the executing write: adapters may read the batch's latest
            # status here, and our own 'executing' row would mask a terminal
            # status written while the batch waited in this claim.
            should_process = await self._adapter.should_process_batch(status_conn, batch=batch)

            if not should_process and not self._adapter.record_skip_as_success:
                # The adapter already wrote a terminal state (e.g. fail_run); an
                # executing/succeeded write here would supersede it as the newer row.
                logger.info(
                    self._event("batch_skipped_no_status_written"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                )
                self._metrics.batches_processed_total.labels(status="skipped").inc()
                return False

            if should_process and await self._stop_for_shutdown(status_conn, [batch], {}):
                return False

            # Pre-increment: if we OOM during processing, recovery sees attempt=N+1
            # and knows this attempt was consumed.
            await self._adapter.update_status(
                status_conn,
                batch_id=batch.id,
                job_state=self._adapter.executing_state,
                attempt=attempt,
                batch_created_at=batch.created_at,
            )
            self._track_executing(batch, attempt)

            if should_process and await self._stop_for_shutdown(status_conn, [batch], {batch.id: attempt}):
                return False

            if should_process:
                if lock_conn is not None:
                    heartbeat_task = asyncio.create_task(self._batch_heartbeat(lock_conn, batch, attempt))
                await self._process_batch(batch)

                # Cancel heartbeat before post-processing DB writes to avoid
                # concurrent use of the group connection (psycopg async
                # connections are not safe for concurrent coroutine access).
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                    heartbeat_task = None
                lock_conn = self._current_lock_conn(batch, lock_conn)
                if lock_conn is not None:
                    status_conn = lock_conn

                await self._adapter.after_batch_processed(status_conn, batch=batch)

            duration = time.monotonic() - start
            self._metrics.batch_processing_duration_seconds.observe(duration)

            await self._verify_ownership(lock_conn, batch)
            await self._adapter.update_status(
                status_conn,
                batch_id=batch.id,
                job_state=self._adapter.succeeded_state,
                attempt=attempt,
                batch_created_at=batch.created_at,
            )
            self._metrics.batches_processed_total.labels(status="success").inc()
            logger.info(
                self._event("batch_processed_ok"),
                batch_id=batch.id,
                run_uuid=batch.run_uuid,
                batch_index=batch.batch_index,
                is_final_batch=batch.is_final_batch,
                duration_seconds=round(duration, 3),
            )
            return True
        except OwnershipLostError:
            raise
        except Exception as err:
            self._metrics.batches_processed_total.labels(status="error").inc()
            self._metrics.batch_retry_total.labels(attempt=str(attempt), error_type=type(err).__name__).inc()

            # The failure path reads and writes on the group connection, which the heartbeat shares.
            await self._stop_heartbeat(heartbeat_task)
            heartbeat_task = None
            await self._handle_batch_failure(batch, attempt, err, lock_conn=lock_conn, status_conn=status_conn)
            return False
        finally:
            self._executing.pop(batch.id, None)
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass

    def _track_executing(self, batch: PendingBatch, attempt: int) -> None:
        self._executing[batch.id] = ExecutingAttempt(
            batch_id=batch.id, batch_created_at=batch.created_at, attempt=attempt
        )

    async def _interruption_history(
        self, conn: psycopg.AsyncConnection[Any], batch: PendingBatch, attempt: int
    ) -> InterruptionHistory:
        return await self._adapter.get_interruption_history(conn, batch_id=batch.id, attempt=attempt)

    async def _retry_budget_spent(
        self, conn: psycopg.AsyncConnection[Any], batch: PendingBatch, attempt: int, *, limit: int
    ) -> tuple[bool, int | None]:
        """Whether ``attempt`` used up ``limit`` retries, with the retries used (None when unknown).

        The retries used are the attempt number minus the earlier deliveries that a consumer
        shutdown cut off. When the history read fails, only the hard cap of ``limit`` plus
        ``max_interruptions`` deliveries counts as spent. Thus a transient read error does not
        fail the run, and a batch still cannot retry forever.
        """
        try:
            history = await self._interruption_history(conn, batch, attempt)
        except Exception as e:
            logger.warning(self._event("interruption_history_read_failed"), batch_id=batch.id, error=str(e))
            return attempt >= limit + self._config.max_interruptions, None
        retries_used = max(0, attempt - history.recovered)
        return retries_used >= limit, retries_used

    async def _handle_batch_failure(
        self,
        batch: PendingBatch,
        attempt: int,
        err: Exception,
        *,
        lock_conn: psycopg.AsyncConnection[Any] | None,
        status_conn: psycopg.AsyncConnection[Any],
    ) -> None:
        """Write the retry/terminal state after a processing error."""
        # After a drop, the failure writes must use the connection the heartbeat swapped in.
        lock_conn = self._current_lock_conn(batch, lock_conn)
        if lock_conn is not None:
            status_conn = lock_conn
        if not self._adapter.is_retryable_error(err):
            # Deterministic failures do not benefit from retrying. Preserve their
            # messages, except for explicitly classified permanent apply errors.
            reason = f"permanent apply error: {err}" if isinstance(err, PermanentBatchApplyError) else str(err)
            if self._adapter.is_expected_user_error(err):
                # Expected upstream/customer condition — the run fails with an actionable
                # message; there is nothing for us to fix, so keep it out of error tracking.
                logger.warning(
                    self._event("batch_failed_expected_user_error"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                    attempt=attempt,
                    error=str(err),
                )
            elif isinstance(err, NonReportableError):
                # Classified as a known-transient or expected condition further down the stack
                # (e.g. DeltaTableRef._capture_unless_transient) — that classification already
                # decided this is noise, regardless of the adapter's own message-pattern checks.
                logger.warning(
                    self._event("batch_failed_non_retryable"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                    attempt=attempt,
                    error=str(err),
                )
            else:
                logger.exception(
                    self._event("batch_failed_non_retryable"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                    attempt=attempt,
                )
                capture_exception(err)
            await self._verify_ownership(lock_conn, batch)
            await self._fail_run(batch, reason=reason, conn=lock_conn)
        elif (
            attempt >= self._config.max_attempts
            and (await self._retry_budget_spent(status_conn, batch, attempt, limit=self._config.max_attempts))[0]
        ):
            reason = f"max retries exceeded: {err}"
            if self._adapter.is_expected_user_error(err) or isinstance(err, NonReportableError):
                # Expected upstream/customer condition, or a sustained blip (e.g.
                # TransientObjectStoreError) — stays out of error tracking even once this
                # batch's own retry budget runs out — it's still not a pipeline defect, no
                # matter how many attempts it survived.
                logger.warning(
                    self._event("batch_failed_no_retries_left"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                    attempt=attempt,
                    error=str(err),
                )
            else:
                logger.exception(
                    self._event("batch_failed_no_retries_left"),
                    batch_id=batch.id,
                    run_uuid=batch.run_uuid,
                    attempt=attempt,
                )
                capture_exception(err)
            await self._verify_ownership(lock_conn, batch)
            await self._fail_run(batch, reason=reason, conn=lock_conn)
        else:
            logger.warning(
                self._event("batch_failed_will_retry"),
                batch_id=batch.id,
                attempt=attempt,
                error=str(err),
            )
            await self._verify_ownership(lock_conn, batch)
            await self._adapter.update_status(
                status_conn,
                batch_id=batch.id,
                job_state=self._adapter.waiting_retry_state,
                attempt=attempt,
                error_response={"error": str(err)[:1000]},
                batch_created_at=batch.created_at,
            )

    async def _fail_run(
        self,
        batch: PendingBatch,
        reason: str,
        conn: psycopg.AsyncConnection[Any] | None = None,
    ) -> None:
        """Fail the run via the adapter; the adapter isolates each step so a failure can't crash the consumer."""
        conn = conn or await self._ensure_poll_conn()

        try:
            await self._adapter.fail_run(conn, batch=batch, reason=reason)
        except Exception as e:
            # Adapters are documented no-raise; this is the engine's backstop so a
            # buggy adapter cannot crash _recovery_sweep or _process_single_inner.
            logger.exception(self._event("adapter_fail_run_raised"), batch_id=batch.id, run_uuid=batch.run_uuid)
            capture_exception(e)
        self._metrics.runs_failed_total.inc()

    async def _recovery_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=self._config.recovery_interval_seconds)
            except TimeoutError:
                pass

            if self._shutdown.is_set():
                break

            try:
                await self._recovery_sweep_with_timeout()
            except psycopg.OperationalError as e:
                if _is_dns_resolution_transient_error(e):
                    logger.warning(self._event("recovery_sweep_dns_unavailable"), error=str(e))
                elif _is_server_not_ready_error(e):
                    logger.warning(self._event("recovery_sweep_db_starting_up"), error=str(e))
                elif _is_connect_timeout_error(e):
                    logger.warning(self._event("recovery_sweep_connect_timeout"), error=str(e))
                elif _is_admin_shutdown_error(e):
                    logger.warning(self._event("recovery_sweep_admin_shutdown"), error=str(e))
                else:
                    self._report_queue_failure(self._event("recovery_sweep_error"), e)
            except Exception as e:
                if _is_schema_lag_error(e):
                    logger.warning(self._event("recovery_sweep_schema_lag"), error=str(e))
                else:
                    self._report_queue_failure(self._event("recovery_sweep_error"), e)

            if not self._holds_gauge_slot and time.monotonic() < self._gauge_warmup_deadline:
                await self._probe_queue_gauges()

            now = time.monotonic()
            if now - self._last_reconcile_monotonic >= self._config.reconcile_interval_seconds:
                self._last_reconcile_monotonic = now
                reconcile_timeout_ctx = asyncio.timeout(self._config.sweep_timeout_seconds)
                try:
                    async with reconcile_timeout_ctx:
                        await self._reconcile_failed_runs(should_abort=reconcile_timeout_ctx.expired)
                except TimeoutError:
                    logger.error(  # noqa: TRY400 — designed recovery path, traceback is noise
                        self._event("reconcile_sweep_timed_out"),
                        timeout_seconds=self._config.sweep_timeout_seconds,
                    )
                    await self._drop_conn("_recovery_conn")
                except psycopg.OperationalError as e:
                    if _is_dns_resolution_transient_error(e):
                        logger.warning(self._event("reconcile_sweep_dns_unavailable"), error=str(e))
                    elif _is_server_not_ready_error(e):
                        logger.warning(self._event("reconcile_sweep_db_starting_up"), error=str(e))
                    elif _is_connect_timeout_error(e):
                        logger.warning(self._event("reconcile_sweep_connect_timeout"), error=str(e))
                    elif _is_admin_shutdown_error(e):
                        logger.warning(self._event("reconcile_sweep_admin_shutdown"), error=str(e))
                    else:
                        self._report_queue_failure(self._event("reconcile_sweep_error"), e)
                except Exception as e:
                    self._report_queue_failure(self._event("reconcile_sweep_error"), e)

    async def _probe_queue_gauges(self) -> None:
        """Sample the queue gauges outside the reconcile cadence; a failed probe must never stop the consumer."""
        probe_timeout_ctx = asyncio.timeout(self._config.sweep_timeout_seconds)
        try:
            async with probe_timeout_ctx:
                self._holds_gauge_slot = await self._with_queue_conn(
                    "_recovery_conn",
                    "observe_queue_gauges",
                    self._adapter.observe_queue_gauges,
                    should_abort=probe_timeout_ctx.expired,
                )
        except Exception:
            self._holds_gauge_slot = False
            logger.warning(self._event("queue_gauge_probe_failed"), exc_info=True)

    async def _recovery_sweep_with_timeout(self) -> None:
        """Run the recovery sweep under the sweep timeout; a sweep that never returns must not stall the consumer."""
        sweep_timeout_ctx = asyncio.timeout(self._config.sweep_timeout_seconds)
        try:
            async with sweep_timeout_ctx:
                await self._recovery_sweep(should_abort=sweep_timeout_ctx.expired)
        except TimeoutError:
            logger.error(  # noqa: TRY400 — designed recovery path, traceback is noise
                self._event("recovery_sweep_timed_out"),
                timeout_seconds=self._config.sweep_timeout_seconds,
            )
            await self._drop_conn("_recovery_conn")

    async def _reconcile_failed_runs(self, *, should_abort: Callable[[], bool] | None = None) -> None:
        """Reconcile runs whose queue batch failed but whose terminal-state write never landed."""
        await self._with_queue_conn(
            "_recovery_conn",
            "reconcile_failed_runs",
            lambda conn: self._adapter.reconcile_failed_runs(
                conn,
                grace_seconds=self._config.reconcile_grace_seconds,
                lookback_seconds=self._config.reconcile_lookback_seconds,
                limit=self._config.reconcile_limit,
            ),
            should_abort=should_abort,
        )

    def _note_poll_failure(self, reason: str, *, duration: float) -> None:
        """Record a failed poll: the success path never reaches the poll histograms,
        so without this a fleet whose polls all fail looks healthier than a slow one."""
        self._consecutive_poll_failures += 1
        self._metrics.poll_failures_total.labels(reason=reason).inc()
        self._metrics.poll_duration_seconds.observe(duration)

    def _poll_retry_delay(self) -> float:
        """Wait before the poll that follows a failed one: the normal poll interval
        plus full jitter over a window that doubles per consecutive failure.

        Full jitter, not a small offset on a fixed backoff: pods that time out
        together otherwise retry together, so a struggling queue DB gets the
        same expensive claim query from the whole fleet at once. The interval
        floor keeps a failing pod from polling faster than a healthy one.
        """
        base = self._config.poll_interval_seconds
        failures = max(self._consecutive_poll_failures, 1)
        exponent = min(failures - 1, POLL_BACKOFF_MAX_DOUBLINGS)
        window = min(base * 2**exponent, POLL_BACKOFF_MAX_SECONDS)
        return base + random.uniform(0, window)

    def _report_health(self) -> None:
        """Report liveness, unless the stuck-batch watchdog or the poll-failure trip fired.

        Withholding the report makes the health server's timeout fail the liveness
        probe, so Kubernetes restarts the pod and the recovery sweep reassigns the
        wedged batch -- a sync thread blocked on a dead sink connection cannot be
        cancelled from the event loop, so a restart is the only real remedy.
        Likewise for polling: a pod whose polls all fail does no work but would
        otherwise report healthy forever.
        """
        if self._health_reporter is None:
            return
        publish_phase_gauges(list(self._inflight_progress.values()))
        threshold = self._config.poll_failure_liveness_threshold
        if threshold is not None and self._consecutive_poll_failures >= threshold:
            now = time.monotonic()
            if now - self._last_poll_failure_log_monotonic > 60:
                self._last_poll_failure_log_monotonic = now
                logger.error(
                    self._event("poll_failure_liveness_tripped"),
                    consecutive_failures=self._consecutive_poll_failures,
                    threshold=threshold,
                )
            return
        timeout = self._config.stuck_batch_timeout_seconds
        if timeout is not None and self._inflight_started:
            now = time.monotonic()
            oldest_id, oldest_started = min(self._inflight_started.items(), key=lambda kv: kv[1])
            if now - oldest_started > timeout:
                progress = self._inflight_progress.get(oldest_id)
                phase, phase_seconds = progress.snapshot() if progress is not None else ("unknown", 0.0)
                if self._stack_dumped_batch_id != oldest_id:
                    # Worker threads can hang in native code while the event loop stays alive, so the
                    # timer-based stall dump never fires. Dump once per stuck batch before the pod restarts.
                    self._stack_dumped_batch_id = oldest_id
                    logger.error(self._event("stuck_batch_stack_dump"), batch_id=oldest_id, phase=phase)
                    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                if now - self._last_stuck_log_monotonic > 60:
                    self._last_stuck_log_monotonic = now
                    logger.error(
                        self._event("stuck_batch_watchdog_tripped"),
                        batch_id=oldest_id,
                        running_seconds=round(now - oldest_started, 1),
                        timeout_seconds=timeout,
                        phase=phase,
                        phase_seconds=round(phase_seconds, 1),
                    )
                return
        self._health_reporter()

    async def _heartbeat_loop(self) -> None:
        """Report liveness on a fixed cadence, independent of batch processing.

        A poll cycle can run far longer than the health timeout (e.g. large final-batch
        compaction), so the main loop's per-poll health report is not enough on its own.
        """
        stall_dump_after = self._config.stall_dump_after_seconds
        try:
            while not self._shutdown.is_set():
                if stall_dump_after is not None:
                    faulthandler.dump_traceback_later(stall_dump_after)
                self._report_health()
                try:
                    await asyncio.wait_for(self._shutdown.wait(), timeout=self._config.heartbeat_interval_seconds)
                except TimeoutError:
                    pass
        finally:
            # The shutdown drain sends no heartbeats, so a timer left armed would dump stacks on every long drain.
            if stall_dump_after is not None:
                faulthandler.cancel_dump_traceback_later()

    async def _recovery_sweep(self, *, should_abort: Callable[[], bool] | None = None) -> None:
        grace_seconds = self._config.recovery_grace_seconds
        assert grace_seconds is not None
        # keep_locks lets advisory-lock sinks (duckgres) hold their probe locks
        # through the re-queue so a concurrent consumer can't pick a batch up
        # mid-recovery. The lease sink ignores it: get_stale_executing already
        # excludes any group with a live lease, and the finally-unlock below is a
        # no-op for leases this pod doesn't own.
        stale = await self._with_queue_conn(
            "_recovery_conn",
            "get_stale_executing",
            lambda conn: self._adapter.get_stale_executing(conn, grace_seconds=grace_seconds, keep_locks=True),
            should_abort=should_abort,
        )
        if not stale:
            self._metrics.recovery_sweeps_total.labels(outcome="clean").inc()
            return

        conn = await self._ensure_recovery_conn()

        logger.info(self._event("recovery_sweep_found_stale_batches"), count=len(stale))
        shutdown_marked_count = 0

        recovery_bound_keys = (
            "team_id",
            "external_data_schema_id",
            "external_data_source_id",
            "external_data_job_id",
            "run_uuid",
            "batch_id",
            "resource_name",
            "log_source_id",
            "attempt",
        )
        try:
            for batch in stale:
                structlog.contextvars.bind_contextvars(
                    team_id=batch.team_id,
                    external_data_schema_id=batch.schema_id,
                    external_data_source_id=batch.source_id,
                    external_data_job_id=batch.job_id,
                    run_uuid=batch.run_uuid,
                    batch_id=batch.id,
                    resource_name=batch.resource_name,
                    log_source_id=batch.schema_id,
                    attempt=batch.latest_attempt,
                )
                try:
                    # Claim the corpse first: once the expired lease is gone, a resurrecting
                    # owner's renew matches nothing, so it can't finish over the re-queue.
                    await self._adapter.delete_expired_lease(conn, team_id=batch.team_id, schema_id=batch.schema_id)
                    if await self._recover_stale_batch(conn, batch):
                        shutdown_marked_count += 1
                finally:
                    structlog.contextvars.unbind_contextvars(*recovery_bound_keys)
        finally:
            # A sweep that stops early counts as unexplained, so an error can never hide a crash.
            outcome = "orphans_found_after_shutdown" if shutdown_marked_count == len(stale) else "orphans_found"
            self._metrics.recovery_sweeps_total.labels(outcome=outcome).inc()
            # Release probe locks held by keep_locks=True (advisory sinks). For the
            # lease sink this only deletes leases this pod owns, so it's a no-op for
            # the abandoned groups recovered above.
            try:
                await self._adapter.unlock(conn, batches=stale, owner_token=self._owner_token)
            except Exception:
                logger.exception(self._event("recovery_sweep_unlock_failed"))

    async def _recover_stale_batch(self, conn: psycopg.AsyncConnection[Any], batch: PendingBatch) -> bool:
        """Re-queue or fail one executing batch whose consumer stopped.

        A consumer that shut down gracefully marked the attempt first. That attempt is an
        interruption: it uses no retry, and only ``max_interruptions`` limits it. An unmarked
        attempt lost its consumer without notice, which is most often an OOM kill caused by the
        batch itself, so it uses a retry as a processing error does.

        Returns True when the attempt carries a shutdown marker.
        """
        history = await self._interruption_history(conn, batch, batch.latest_attempt)
        if history.shutdown_marked:
            interruptions = history.recovered + 1
            if interruptions > self._config.max_interruptions:
                logger.warning(
                    self._event("batch_recovered_max_interruptions_exceeded"),
                    attempt=batch.latest_attempt,
                    interruptions=interruptions,
                )
                self._metrics.batch_interruptions_total.labels(outcome="cap_exceeded").inc()
                await self._fail_run(
                    batch,
                    reason=f"max interruptions exceeded (loading stopped {interruptions} times by a worker shutdown)",
                    conn=conn,
                )
                return True
            error_response: dict[str, Any] = {
                "error": "executing interrupted by worker shutdown",
                INTERRUPTED_KEY: True,
            }
            recovered_event = "batch_recovered_after_interruption"
        else:
            retries_used = batch.latest_attempt - history.recovered
            if retries_used >= self._config.max_attempts:
                logger.warning(
                    self._event("batch_recovered_max_retries_exceeded"),
                    attempt=batch.latest_attempt,
                    retries_used=retries_used,
                )
                # fail_run's bulk write re-reads each batch's latest status in-statement and
                # targets only non-terminal ones, so it can't flip a meanwhile-succeeded batch.
                await self._fail_run(batch, reason="max retries exceeded (likely OOM)", conn=conn)
                return False
            error_response = {"error": "executing timed out - pod restart or OOM"}
            recovered_event = "batch_recovered_for_retry"
        try:
            await self._adapter.update_status(
                conn,
                batch_id=batch.id,
                job_state=self._adapter.waiting_retry_state,
                attempt=batch.latest_attempt,
                error_response=error_response,
                batch_created_at=batch.created_at,
                expected_state_changed_at=batch.state_changed_at,
            )
        except OwnershipLostError:
            # The state moved after the stale scan (owner finished, or the batch
            # went terminal): leave it, without aborting the rest of the sweep.
            logger.info(self._event("batch_recovery_skipped_state_moved"), batch_id=batch.id)
            return history.shutdown_marked
        if history.shutdown_marked:
            self._metrics.batch_interruptions_total.labels(outcome="recovered").inc()
            logger.warning(
                self._event(recovered_event), attempt=batch.latest_attempt, interruptions=history.recovered + 1
            )
        else:
            logger.warning(self._event(recovered_event), attempt=batch.latest_attempt)
        return history.shutdown_marked

    async def _mark_shutdown_interruptions(self) -> None:
        """Mark the attempts still running at shutdown, so the recovery sweep spends no retry on them.

        Best-effort on a fresh connection, because a group task may be using its own connection
        or the poll connection at this moment. An attempt that is not marked uses a retry.
        """
        attempts = list(self._executing.values())
        if not attempts:
            return
        try:
            async with asyncio.timeout(SHUTDOWN_MARK_TIMEOUT_SECONDS):
                conn = await self._connect()
        except Exception as e:
            self._log_mark_failure(attempts, e)
            return
        try:
            await self._write_shutdown_markers(conn, attempts)
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.close(), timeout=SHUTDOWN_MARK_TIMEOUT_SECONDS)

    async def _stop_for_shutdown(
        self, conn: psycopg.AsyncConnection[Any], batches: list[PendingBatch], attempts: dict[str, int]
    ) -> bool:
        """Return True when the consumer shuts down, so that the caller does not start a load.

        ``attempts`` holds the attempts that the caller already wrote as 'executing'. This method
        marks them, because the shutdown snapshot in ``_close`` can come before the caller tracks
        them. Without the marker, the recovery sweep would count those attempts as retries.
        """
        if not self._shutdown.is_set():
            return False
        logger.info(
            self._event("shutdown_before_load"),
            batch_ids=[batch.id for batch in batches],
            executing=len(attempts),
        )
        executing = [
            ExecutingAttempt(batch_id=batch.id, batch_created_at=batch.created_at, attempt=attempts[batch.id])
            for batch in batches
            if batch.id in attempts
        ]
        if executing:
            await self._write_shutdown_markers(conn, executing)
        return True

    async def _write_shutdown_markers(
        self, conn: psycopg.AsyncConnection[Any], attempts: list[ExecutingAttempt]
    ) -> None:
        """Best-effort: an attempt that is not marked uses a retry, as before."""
        try:
            async with asyncio.timeout(SHUTDOWN_MARK_TIMEOUT_SECONDS):
                marked = await self._adapter.mark_shutdown_interruptions(conn, attempts=attempts)
        except Exception as e:
            self._log_mark_failure(attempts, e)
            return
        self._metrics.batch_interruptions_total.labels(outcome="marked_on_shutdown").inc(marked)
        logger.info(self._event("shutdown_interruptions_marked"), count=marked, executing=len(attempts))

    def _log_mark_failure(self, attempts: list[ExecutingAttempt], error: Exception) -> None:
        logger.warning(
            self._event("shutdown_interruptions_mark_failed"),
            count=len(attempts),
            error=str(error) or type(error).__name__,
        )

    async def _release_queue_gauges_slot(self) -> None:
        """Best-effort: a slow or failing queue DB must never delay or fail the shutdown."""
        conn = self._recovery_conn
        if conn is None or conn.closed or conn.broken:
            return
        try:
            async with asyncio.timeout(GAUGE_SLOT_RELEASE_TIMEOUT_SECONDS):
                await self._adapter.release_queue_gauges_slot(conn)
        except Exception as e:
            logger.warning(self._event("release_queue_gauges_slot_failed"), error=str(e) or type(e).__name__)

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._shutdown.set)

    async def _close(self) -> None:
        self._shutdown.set()

        for task in (self._recovery_task, self._heartbeat_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # Before the drain: the marker has to land before the pod stops, and the drain can use
        # up the termination grace period.
        await self._mark_shutdown_interruptions()

        # Free the gauge slot before the drain: no pod samples while the old holder drains.
        await self._release_queue_gauges_slot()

        # Drain in-flight group tasks; each task releases its own lease and closes its connection.
        if self._in_flight:
            logger.info(self._event("draining_in_flight_groups"), count=len(self._in_flight))
            tasks = list(self._in_flight.values())
            done, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_DRAIN_TIMEOUT_SECONDS)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=5.0)
            self._metrics.active_groups.dec(len(self._in_flight))
            self._in_flight.clear()

        if self._recovery_conn is not None and not self._recovery_conn.closed:
            await self._recovery_conn.close()

        # Release every group we own so a surviving pod can reclaim it immediately
        # instead of waiting out the lease TTL. Best-effort: if the connection is
        # broken (or this is a SIGKILL we never reach), the lease just expires.
        if self._poll_conn is not None and not self._poll_conn.closed and not self._poll_conn.broken:
            try:
                await self._adapter.release_all_owned(self._poll_conn, owner_token=self._owner_token)
            except Exception as e:
                if _is_admin_shutdown_error(e):
                    # Admin-initiated disconnect during teardown is expected; the lease just expires.
                    logger.warning(self._event("release_all_owned_admin_shutdown"), error=str(e))
                elif _is_transient_connection_error(e, self._poll_conn):
                    # The connection died mid-teardown rather than release_all_owned itself
                    # being wrong — nothing to retry with here, so the lease just expires
                    # per the comment above.
                    logger.warning(self._event("release_all_owned_connection_dropped"), error=str(e))
                elif _is_read_only_transaction_error(e):
                    # A failover mid-teardown rejects the DELETE the same way it would any
                    # other write; nothing to retry with here either, so the lease just
                    # expires per the comment above.
                    logger.warning(self._event("release_all_owned_read_only_transaction"), error=str(e))
                else:
                    logger.exception(self._event("release_all_owned_failed_on_shutdown"))
                    capture_exception(e)
        if self._poll_conn is not None and not self._poll_conn.closed:
            await self._poll_conn.close()

        logger.info(self._event("batch_consumer_stopped"))

    def _event(self, name: str) -> str:
        if not self._adapter.log_prefix:
            return name
        return f"{self._adapter.log_prefix}_{name}"


ProcessBatchFn = Callable[[PendingBatch], Coroutine[Any, Any, None]]
ProcessBatchesFn = Callable[[list[PendingBatch]], Coroutine[Any, Any, None]]


def _group_key(batch: PendingBatch) -> tuple[int, str]:
    return getattr(batch, "consumer_group_key", (batch.team_id, batch.schema_id))


def _group_by_key(batches: list[PendingBatch]) -> dict[tuple[int, str], list[PendingBatch]]:
    groups: dict[tuple[int, str], list[PendingBatch]] = defaultdict(list)
    for batch in batches:
        groups[_group_key(batch)].append(batch)
    return groups
