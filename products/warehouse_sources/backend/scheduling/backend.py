"""Decide which scheduler runs a schema.

The flag records intent only. A later migrate command removes the Temporal Schedule.
The queue scheduler fires only schemas whose Temporal Schedule it removed.
"""

from __future__ import annotations

import time
import threading
from typing import TYPE_CHECKING

from django.conf import settings

import structlog
from cachetools import TTLCache

from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_schema_flag_enabled

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema

logger = structlog.get_logger(__name__)

QUEUE_SCHEDULER_FLAG = "warehouse-queue-scheduler"
DEFAULT_CACHE_TTL_SECONDS = 60.0
_CACHE_MAX_SIZE = 100_000

# The timer looks up time.monotonic on each call, so that a test can move the clock.
_cache: TTLCache[str, bool] = TTLCache(
    maxsize=_CACHE_MAX_SIZE, ttl=DEFAULT_CACHE_TTL_SECONDS, timer=lambda: time.monotonic()
)
# TTLCache mutates on read to drop expired entries, so reads need the lock as well as writes.
_cache_lock = threading.Lock()


def uses_queue_scheduler(schema: ExternalDataSchema) -> bool:
    """Return True when the flag routes this schema to the queue scheduler.

    Any failure returns False, so the schema stays on Temporal.
    """
    key = str(schema.id)
    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None:
        return cached

    # Evaluate outside the lock, so that one slow flag request does not block every other thread.
    try:
        enabled = is_schema_flag_enabled(schema, QUEUE_SCHEDULER_FLAG, raise_on_error=True)
    except Exception:
        logger.warning("queue_scheduler_flag_failed", schema_id=key, exc_info=True)
        return False

    with _cache_lock:
        _cache[key] = enabled
    return enabled


def clear_queue_scheduler_cache() -> None:
    with _cache_lock:
        _cache.clear()


def queue_scheduler_firing_enabled() -> bool:
    return bool(settings.WAREHOUSE_QUEUE_SCHEDULER_FIRING_ENABLED)
