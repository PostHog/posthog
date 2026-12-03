"""The deltalite primary-key index mode of a sync, and the keys a compaction indexes.

The mode comes from a multivariate flag that is evaluated once per job in each process and then
cached, because the loader writes many batches of one job and a flag call per batch costs a
Postgres query and a remote flag request. A missing flag, an unknown variant or an evaluation
failure gives `off`. The index never changes which rows an upsert writes, so batches of one job
that see different modes (for example on two pods around a flag change) stay correct.
"""

import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Literal, cast

import structlog

from posthog.exceptions_capture import capture_exception
from posthog.sync import database_sync_to_async_pool

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import normalize_column_name
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import team_flag_variant

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob

logger = structlog.get_logger(__name__)

PK_INDEX_FLAG = "warehouse-deltalite-pk-index"

PkIndexMode = Literal["off", "write", "shadow", "on"]
PK_INDEX_MODES: frozenset[str] = frozenset({"off", "write", "shadow", "on"})

# Sync types whose loads go through the deltalite upsert. Other tables never read an index. A schema
# keeps `webhook` and `xmin`, and its batches carry `incremental`.
UPSERT_SYNC_TYPES = frozenset({"incremental", "cdc", "webhook", "xmin"})

_MAX_CACHED_JOBS = 4096


class _JobModeCache:
    """A bounded LRU of job id to mode. The per-job lock makes concurrent batches of one job wait
    for one evaluation instead of each making their own."""

    def __init__(self, max_entries: int = _MAX_CACHED_JOBS) -> None:
        self._max_entries = max_entries
        self._modes: OrderedDict[str, PkIndexMode] = OrderedDict()
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def get(self, job_id: str) -> PkIndexMode | None:
        with self._lock:
            mode = self._modes.get(job_id)
            if mode is not None:
                self._modes.move_to_end(job_id)
            return mode

    def get_or_resolve(self, job_id: str, resolve: Callable[[], PkIndexMode]) -> PkIndexMode:
        with self._lock:
            job_lock = self._locks.setdefault(job_id, threading.Lock())
        with job_lock:
            cached = self.get(job_id)
            if cached is not None:
                return cached
            mode = resolve()
            with self._lock:
                self._modes[job_id] = mode
                self._modes.move_to_end(job_id)
                while len(self._modes) > self._max_entries:
                    evicted, _ = self._modes.popitem(last=False)
                    self._locks.pop(evicted, None)
                self._locks.pop(job_id, None)
            return mode

    def clear(self) -> None:
        with self._lock:
            self._modes.clear()
            self._locks.clear()


_CACHE = _JobModeCache()


def parse_pk_index_mode(variant: object) -> PkIndexMode:
    if isinstance(variant, str) and variant in PK_INDEX_MODES:
        return cast(PkIndexMode, variant)
    return "off"


def resolve_pk_index_mode(team_id: int, schema_id: str | None) -> PkIndexMode:
    """Evaluate the flag. Never raises: any failure is `off`."""
    try:
        variant = team_flag_variant(team_id, PK_INDEX_FLAG, schema_id=schema_id)
    except Exception as e:
        capture_exception(e)
        logger.warning("pk_index_flag_evaluation_failed", team_id=team_id, schema_id=schema_id, error=str(e))
        return "off"
    mode = parse_pk_index_mode(variant)
    if variant is not None and mode == "off" and variant != "off":
        logger.warning("pk_index_flag_unknown_variant", team_id=team_id, schema_id=schema_id, variant=variant)
    return mode


def pk_index_mode_for_job_sync(job: "ExternalDataJob") -> PkIndexMode:
    try:
        job_id = str(job.id)
        team_id = job.team_id
        schema_id = str(job.schema_id) if job.schema_id is not None else None
    except Exception as e:
        capture_exception(e)
        return "off"
    return _CACHE.get_or_resolve(job_id, lambda: resolve_pk_index_mode(team_id, schema_id))


async def pk_index_mode_for_job(job: "ExternalDataJob") -> PkIndexMode:
    """The mode of this job's deltalite upserts and compactions. Evaluates the flag on the first
    call for the job in this process; later calls read the cache."""
    try:
        cached = _CACHE.get(str(job.id))
        if cached is not None:
            return cached
        return await database_sync_to_async_pool(pk_index_mode_for_job_sync)(job)
    except Exception as e:
        capture_exception(e)
        return "off"


def clear_pk_index_mode_cache() -> None:
    _CACHE.clear()


def index_primary_keys(primary_keys: Sequence[str] | None, table_columns: Sequence[str]) -> list[str] | None:
    """The keys a compaction indexes, normalized and filtered like the upsert's keys, or None.

    The upsert keeps the configured keys that are columns of its batch, in their order. A
    compaction must index the same keys, or the index entries it writes do not match the upsert's
    key signature and the upsert reads those files again.
    """
    if not primary_keys:
        return None
    columns = set(table_columns)
    keys = [n for key in primary_keys if (n := normalize_column_name(key)) in columns]
    return keys or None


def upsert_primary_keys(sync_type: str | None, primary_keys: Sequence[str] | None) -> list[str] | None:
    """The keys to index on compaction: the merge keys of a table that deltalite upserts, else None."""
    if sync_type not in UPSERT_SYNC_TYPES or not primary_keys:
        return None
    return list(primary_keys)
