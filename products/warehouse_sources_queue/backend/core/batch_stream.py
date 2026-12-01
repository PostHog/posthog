"""
Publish queue batch state changes to a Redis Stream, for live views of the queue.

The warehouse sources admin app reads the stream to show batches that start and
finish between two of its database polls. The stream is advisory: the admin app
takes its counts from the database, so a lost entry costs nothing. A queue write
must never wait for Redis or fail because of it, so publishing works like this:

- ``jobs_db`` calls :func:`publish_to_batch_stream` after a write. It publishes only
  when the connection has no open transaction, which means that the write has
  committed. A write inside a caller's transaction publishes nothing, because
  this module cannot see whether that transaction commits.
- :func:`publish_to_batch_stream` puts the entries in a bounded in-process buffer and
  returns. When the buffer is full, it drops the new entries.
- One daemon thread per process sends the buffer with ``XADD ... MAXLEN ~ N`` in
  a non-transactional pipeline. It catches every Redis error, drops the entries
  it could not send, and waits with backoff before it tries again.

A synchronous ``XADD`` on the write path would put a Redis round trip, and during
a Redis outage a full socket timeout, on every status write. The consumer runs
its status writes on one asyncio event loop, so that wait would stop every group
that the pod processes. The thread keeps the cost on the write path at one
``deque.extend`` under a lock.

The ``warehouse-sources-queue-batch-stream`` feature flag gates publishing. It is
evaluated locally, with no request to the flags service, and the result is cached
for ``FLAG_CACHE_TTL_SECONDS``. Use release conditions that local evaluation can
decide, such as a rollout percentage or the ``region`` person property.

Stream entries are flat string maps. See :meth:`BatchStreamEntry.to_stream_fields` for
the field names and formats that the admin app reads.
"""

from __future__ import annotations

import os
import re
import time
import atexit
import threading
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any, Literal

from django.conf import settings

import psycopg
import structlog
from prometheus_client import Counter
from psycopg.pq import TransactionStatus

from posthog.dataclasses import frozen
from posthog.ph_client import feature_enabled_or_false
from posthog.redis import get_client

logger = structlog.get_logger(__name__)

BATCH_STREAM_FLAG = "warehouse-sources-queue-batch-stream"
FLAG_DISTINCT_ID = "warehouse-sources-queue"
FLAG_CACHE_TTL_SECONDS = 30.0

# Entries waiting for the sender thread. Past this, new entries are dropped, so a long
# Redis outage costs at most this many entries of memory per process.
BUFFER_MAX_ENTRIES = 10_000
# Entries in one pipeline round trip.
PIPELINE_MAX_ENTRIES = 500
REDIS_SOCKET_TIMEOUT_SECONDS = 1.0
REDIS_CONNECT_TIMEOUT_SECONDS = 1.0
ERROR_BACKOFF_INITIAL_SECONDS = 1.0
ERROR_BACKOFF_MAX_SECONDS = 30.0
EXIT_FLUSH_TIMEOUT_SECONDS = 1.0

# The batch states in sourcebatch.latest_state, plus 'claimed': a consumer took the
# group lease for the batch. A claim does not change latest_state in the database.
BatchStreamState = Literal["pending", "claimed", "executing", "succeeded", "waiting_retry", "failed", "waiting"]

# error_class values that this module writes itself, in addition to exception class names.
ERROR_CLASS_SHUTDOWN = "shutdown"
ERROR_CLASS_INTERRUPTED = "interrupted"
ERROR_CLASS_SUPERSEDED = "superseded"
ERROR_CLASS_RUN_FAILED = "run_failed"
ERROR_CLASS_JOB_FAILED = "job_failed"
ERROR_CLASS_GENERIC = "error"

# error_response holds free text that can contain customer data, so only a value that
# looks like a class name leaves the process.
_ERROR_CLASS_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,63}$")

BATCH_STREAM_ENTRIES_TOTAL = Counter(
    "warehouse_pg_queue_batch_stream_entries_total",
    "Batch state-change entries in the Redis Stream, by outcome: published, or dropped "
    "because the buffer was full or Redis refused or timed out.",
    labelnames=["outcome"],
)


@frozen
class BatchStreamEntry:
    batch_id: str
    created_at: datetime | None
    team_id: int
    schema_id: str
    source_id: str
    run_uuid: str
    state: BatchStreamState
    attempt: int
    row_count: int
    byte_size: int
    sync_type: str
    error_class: str | None = None

    def to_stream_fields(self, *, ts_ms: int) -> dict[str, str]:
        return {
            "batch_id": self.batch_id,
            "created_at": self.created_at.isoformat() if self.created_at is not None else "",
            "team_id": str(self.team_id),
            "schema_id": self.schema_id,
            "source_id": self.source_id,
            "run_uuid": self.run_uuid,
            "state": self.state,
            "attempt": str(self.attempt),
            "row_count": str(self.row_count),
            "byte_size": str(self.byte_size),
            "sync_type": self.sync_type,
            "ts": str(ts_ms),
            "error_class": self.error_class or "",
        }


@frozen
class _QueuedEntry:
    entry: BatchStreamEntry
    ts_ms: int


def error_class_from_response(error_response: dict[str, Any] | None) -> str | None:
    """Reduce a status row's error_response to a short class name that is safe to publish."""
    if not error_response:
        return None
    explicit = error_response.get("error_class")
    if isinstance(explicit, str) and _ERROR_CLASS_PATTERN.match(explicit):
        return explicit
    if error_response.get("superseded") is True:
        return ERROR_CLASS_SUPERSEDED
    if error_response.get("interrupted") is True:
        return ERROR_CLASS_INTERRUPTED
    if error_response.get("shutdown") is True:
        return ERROR_CLASS_SHUTDOWN
    return ERROR_CLASS_GENERIC


def entries_from_rows(
    rows: Iterable[Sequence[Any]], *, error_class: str | None, state: BatchStreamState | None = None
) -> list[BatchStreamEntry]:
    """Build entries from rows in ``STREAM_RETURNING_COLUMNS`` order.

    ``state`` overrides the row's latest_state, for transitions that do not change it.
    """
    entries = []
    for row in rows:
        if row[0] is None:
            continue
        entries.append(
            BatchStreamEntry(
                batch_id=str(row[0]),
                created_at=row[1],
                team_id=int(row[2]),
                schema_id=str(row[3]),
                source_id=str(row[4]),
                run_uuid=str(row[5]),
                row_count=int(row[6]),
                byte_size=int(row[7]),
                sync_type=str(row[8]),
                state=state or row[9],
                attempt=int(row[10]),
                error_class=error_class,
            )
        )
    return entries


# The batch columns a queue write returns so that it can publish its entries. The order
# matches entries_from_rows.
STREAM_RETURNING_COLUMNS = (
    "b.id, b.created_at, b.team_id, b.schema_id, b.source_id, b.run_uuid, "
    "b.row_count, b.byte_size, b.sync_type, b.latest_state, b.latest_attempt"
)


def _stream_redis_url() -> str:
    return getattr(settings, "WAREHOUSE_SOURCES_QUEUE_STREAM_REDIS_URL", "") or ""


class BatchStreamPublisher:
    def __init__(
        self,
        *,
        buffer_max_entries: int = BUFFER_MAX_ENTRIES,
        pipeline_max_entries: int = PIPELINE_MAX_ENTRIES,
        flag_cache_ttl_seconds: float = FLAG_CACHE_TTL_SECONDS,
        error_backoff_initial_seconds: float = ERROR_BACKOFF_INITIAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._error_backoff_initial_seconds = error_backoff_initial_seconds
        self._buffer_max_entries = buffer_max_entries
        self._pipeline_max_entries = pipeline_max_entries
        self._flag_cache_ttl_seconds = flag_cache_ttl_seconds
        self._clock = clock
        self._flag_value = False
        self._flag_expires_at = float("-inf")
        self._reset_worker_state()

    def _reset_worker_state(self) -> None:
        self._lock = threading.Lock()
        self._buffer: deque[_QueuedEntry] = deque()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._thread: threading.Thread | None = None
        self._pid = os.getpid()

    def is_enabled(self) -> bool:
        now = self._clock()
        if now < self._flag_expires_at:
            return self._flag_value
        try:
            value = bool(_stream_redis_url()) and feature_enabled_or_false(
                BATCH_STREAM_FLAG,
                FLAG_DISTINCT_ID,
                person_properties={"region": str(getattr(settings, "CLOUD_DEPLOYMENT", "") or "")},
                only_evaluate_locally=True,
                send_feature_flag_events=False,
            )
        except Exception:
            logger.warning("batch_stream_flag_evaluation_failed", exc_info=True)
            value = False
        self._flag_value = value
        self._flag_expires_at = now + self._flag_cache_ttl_seconds
        return value

    def enqueue(self, entries: Sequence[BatchStreamEntry]) -> None:
        if not entries:
            return
        ts_ms = int(time.time() * 1000)
        with self._lock:
            # A forked child gets a copy of the lock and buffer but not the sender thread.
            if self._pid != os.getpid():
                self._reset_worker_state()
            self._ensure_sender()
            room = max(self._buffer_max_entries - len(self._buffer), 0)
            accepted = entries[:room]
            self._buffer.extend(_QueuedEntry(entry=entry, ts_ms=ts_ms) for entry in accepted)
            if accepted:
                self._idle.clear()
        dropped = len(entries) - len(accepted)
        if dropped:
            BATCH_STREAM_ENTRIES_TOTAL.labels(outcome="dropped_buffer_full").inc(dropped)
        self._wake.set()

    def flush(self, timeout_seconds: float) -> bool:
        """Wait until the sender has handled every buffered entry. Returns False on timeout."""
        return self._idle.wait(timeout=timeout_seconds)

    def _ensure_sender(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="warehouse-queue-batch-stream", daemon=True)
        self._thread.start()

    def _take(self) -> list[_QueuedEntry]:
        with self._lock:
            count = min(len(self._buffer), self._pipeline_max_entries)
            taken = [self._buffer.popleft() for _ in range(count)]
            if not taken:
                self._idle.set()
            return taken

    def _run(self) -> None:
        backoff = self._error_backoff_initial_seconds
        while True:
            self._wake.wait()
            self._wake.clear()
            while batch := self._take():
                if self._send(batch):
                    backoff = self._error_backoff_initial_seconds
                    continue
                # Redis is down or slow. Waiting here lets the buffer fill and drop new
                # entries, instead of one failing round trip per write.
                time.sleep(backoff)
                backoff = min(backoff * 2, ERROR_BACKOFF_MAX_SECONDS)

    def _send(self, batch: list[_QueuedEntry]) -> bool:
        try:
            client = get_client(
                _stream_redis_url(),
                socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
            )
            stream = settings.WAREHOUSE_SOURCES_QUEUE_STREAM_NAME
            maxlen = settings.WAREHOUSE_SOURCES_QUEUE_STREAM_MAXLEN
            pipe = client.pipeline(transaction=False)
            for queued in batch:
                fields: dict[Any, Any] = queued.entry.to_stream_fields(ts_ms=queued.ts_ms)
                pipe.xadd(stream, fields, maxlen=maxlen, approximate=True)
            pipe.execute()
        except Exception:
            BATCH_STREAM_ENTRIES_TOTAL.labels(outcome="dropped_redis_error").inc(len(batch))
            logger.warning("batch_stream_publish_failed", dropped=len(batch), exc_info=True)
            return False
        BATCH_STREAM_ENTRIES_TOTAL.labels(outcome="published").inc(len(batch))
        return True


_publisher = BatchStreamPublisher()
atexit.register(lambda: _publisher.flush(EXIT_FLUSH_TIMEOUT_SECONDS))


def get_publisher() -> BatchStreamPublisher:
    return _publisher


def connection_is_committed(conn: psycopg.Connection[Any] | psycopg.AsyncConnection[Any]) -> bool:
    return conn.info.transaction_status == TransactionStatus.IDLE


def publish_to_batch_stream(
    conn: psycopg.Connection[Any] | psycopg.AsyncConnection[Any],
    build_entries: Callable[[], Sequence[BatchStreamEntry]],
) -> None:
    """Publish the entries of a committed queue write. Never raises.

    ``build_entries`` runs only when the flag is on, so a disabled publisher costs one
    cached flag read per write.
    """
    try:
        publisher = get_publisher()
        if not publisher.is_enabled():
            return
        if not connection_is_committed(conn):
            logger.debug("batch_stream_skipped_open_transaction")
            return
        publisher.enqueue(build_entries())
    except Exception:
        logger.warning("batch_stream_enqueue_failed", exc_info=True)
