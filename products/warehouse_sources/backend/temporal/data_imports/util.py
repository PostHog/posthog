import re
import time
import zlib
import errno
import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import TYPE_CHECKING, Literal, Optional, ParamSpec, TypeVar
from uuid import uuid4

from django.conf import settings
from django.db import OperationalError as DjangoOperationalError

import psycopg
import botocore.exceptions
from s3fs.core import MANAGED_COPY_THRESHOLD
from structlog.types import FilteringBoundLogger

from posthog.exceptions import capture_exception
from posthog.settings.utils import get_from_env
from posthog.temporal.common.db_errors import is_transient_db_error
from posthog.temporal.common.errors import NonReportableError
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.utils import close_stale_db_connections
from posthog.utils import str_to_bool

from products.data_warehouse.backend.facade.api import aget_s3_client
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.post_load_phases import (
    note_post_load_phase,
    post_load_phase,
)
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import (
    QueryFolderPointerHistory,
    query_folder_slot_names,
)

if TYPE_CHECKING:
    from s3fs import S3FileSystem

LOGGER = get_logger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

# ConnectionError and HTTPClientError cover every subclass is_transient_object_store_error treats
# as a transient object-store blip. EndpointConnectionError, ConnectionClosedError and
# ResponseStreamingError do not subclass OSError, so a bare `except OSError` does not catch them.
# ConnectTimeoutError, SSLError, ProxyConnectionError and ReadTimeoutError do subclass OSError,
# through multiple inheritance from requests.exceptions.RequestException, so a bare `except OSError`
# already catches those. A best-effort delete of old query folders hitting one of these is not worth
# an error-tracking issue, because the age-based GC removes the timestamped folder on a later sync.
# The file-copy loop in prepare_s3_files_for_querying retries them with backoff for the same reason.
_TRANSIENT_S3_CONNECTION_EXCEPTIONS = (
    botocore.exceptions.ConnectionError,  # covers EndpointConnectionError, ConnectTimeoutError, ...
    botocore.exceptions.HTTPClientError,  # covers ReadTimeoutError, ConnectionClosedError, ...
)


def _is_transient_s3_connection_error(error: BaseException) -> bool:
    return isinstance(error, _TRANSIENT_S3_CONNECTION_EXCEPTIONS)


# s3fs turns an S3 error response into a Python exception by error code
# (``s3fs/errors.py::translate_boto_error``) and keeps the original ``ClientError`` on ``__cause__``.
# Every code S3 uses to ask a client to back off - ``SlowDown``, ``ServiceUnavailable``,
# ``OperationAborted`` and the bare 503/409 statuses - maps onto ``errno.EBUSY``, so the errno
# identifies "busy, come back later" without matching a vendor's free-text message. The code itself
# is read too, for a ``ClientError`` that reaches us untranslated.
_S3_THROTTLING_ERROR_CODES = frozenset({"SlowDown", "ServiceUnavailable", "OperationAborted", "503", "409"})


def _s3_error_code(error: BaseException) -> Optional[str]:
    client_error = error if isinstance(error, botocore.exceptions.ClientError) else error.__cause__
    if not isinstance(client_error, botocore.exceptions.ClientError):
        return None
    code = client_error.response.get("Error", {}).get("Code")
    return str(code) if code is not None else None


def _is_s3_throttling_error(error: BaseException) -> bool:
    """True when the object store refused the request to protect itself, rather than failing it.

    The same request succeeds once the rate drops, so the caller retries with backoff instead of
    reporting. Bulk operations hit this the hardest: one recursive delete of a query folder is a
    list plus a batched DeleteObjects against a single prefix, which is exactly the shape S3
    rate-limits.
    """
    if isinstance(error, OSError) and error.errno == errno.EBUSY:
        return True
    return _s3_error_code(error) in _S3_THROTTLING_ERROR_CODES


class S3OperationError(Exception):
    """An operation on PostHog's own data-warehouse bucket failed for a reason a retry cannot fix.

    Denied permissions and a storage backend out of free space both reach us as the raw s3fs text,
    which names our bucket, one team's folder and the object key. That text is not only logged: an
    activity failure we do not classify has its message stored as the ``latest_error`` a customer
    reads (``external_data_job.py::_customer_facing_error``), and it is also the title error
    tracking groups on, where a per-object message splits one condition across many issues. This
    error's message names the operation and the kind of path instead, and the original error stays
    on ``__cause__`` for the logs and the captured exception chain.

    Deliberately not a ``NonReportableError``: these conditions need a human, so they must still
    reach error tracking.
    """

    def __init__(self, operation: str, cause: BaseException) -> None:
        super().__init__(
            f"PostHog couldn't {operation}. The problem is in PostHog's own storage, not in "
            "your data. The next scheduled run will try again."
        )
        self.operation = operation
        # Set here rather than through ``raise ... from cause`` so a site that reports this error
        # without raising it keeps the original too.
        self.__cause__ = cause


class _CopySkippedError(Exception):
    """A copy that never started because another copy in the same attempt already failed.

    Not a real failure: the file stays uncopied, so the next attempt's ``pending_copies()`` picks
    it up again. Excluded from an attempt's error classification for that reason.
    """


class NonRetryableException(NonReportableError):
    """Raised only for errors already classified as a permanent customer/upstream condition
    (bad credentials, denied permissions, a deleted remote) via a source's
    ``get_non_retryable_errors`` or an equivalent shared-code check, never for a fresh,
    unclassified failure. Subclassing ``NonReportableError`` keeps that already-known condition
    out of error tracking instead of reporting it as a new bug on every occurrence."""

    @property
    def cause(self) -> Optional[BaseException]:
        """Cause of the exception.

        This is the same as ``Exception.__cause__``.
        """
        return self.__cause__


class PostHogInternalDatabaseError(Exception):
    """Raised when shared pipeline code fails to reach PostHog's own database.

    A transient connectivity blip reaching our database (e.g. a DNS hiccup resolving our
    host) stringifies with the same wording (e.g. "Name or service not known") a customer's
    misconfigured source host would produce. Sources' `get_non_retryable_errors` match on
    that wording to stop syncs against a permanently broken customer host, so this error's
    message intentionally avoids those substrings to keep it retryable instead of being
    misclassified as a permanent failure of the source being synced.
    """


# Transient failures reaching PostHog's own database, matched on the wording psycopg reports.
# `is_transient_db_error` deliberately leaves connect-time failures out, because it also classifies
# errors raised against a customer-supplied host, where a name that does not resolve or a port that
# refuses a connection is permanent misconfiguration. Code whose only database is ours reads the
# same wording the other way round: our host stops resolving, or refuses a connection, while
# infrastructure moves under a long-lived worker, and a later attempt reaches the database again.
# The list stays this narrow because psycopg reports a rejected password and a missing database
# through the same OperationalError class, and those must keep failing fast.
_TRANSIENT_INTERNAL_DB_MARKERS = (
    # Our host did not resolve. psycopg resolves the host itself and reports whatever
    # getaddrinfo returned, so which of these wordings arrives depends on how resolution failed
    # (EAI_NONAME, EAI_AGAIN, EAI_NODATA and EAI_FAIL respectively), and the last one is libpq's
    # equivalent. EAI_FAIL belongs here too: our host name comes from our own configuration, so a
    # resolver that answers "non-recoverable" is describing the resolver, not the name.
    "name or service not known",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "non-recoverable failure in name resolution",
    "could not translate host name",
    # Nothing accepts a connection on the port, because the pooler or the database is restarting
    # or its endpoint is being re-pointed.
    "connection refused",
    # psycopg raises this only while establishing a connection, never mid-query. Every caller here
    # reconnects to a database it was already talking to moments earlier, so a connect-time timeout
    # is our own database being momentarily slow to accept, not a config problem. Mirrors
    # `_is_connect_timeout_error` in products/warehouse_sources_queue/backend/core/batch_consumer.py,
    # which treats a connect timeout on the queue DB connection the same way.
    "connection timeout expired",
)

# The tightest start_to_close timeout among the activities that use this is one minute, so the
# retry budget has to stay well inside it. 4 attempts spend 14s on backoff (2+4+8s), and a failed
# attempt adds almost nothing because an unresolvable name and a refused port both fail at once.
_INTERNAL_DB_MAX_ATTEMPTS = 4


def is_transient_internal_db_error(error: BaseException) -> bool:
    """Whether `error` is a transient failure reaching PostHog's own database.

    Only for code that talks to our database. Never classify a connection to a customer's source
    database with this, because there the same psycopg wording means the customer's host is
    misconfigured and the sync has to stop instead of retrying.
    """
    if is_transient_db_error(error):
        return True
    if not isinstance(error, DjangoOperationalError | psycopg.OperationalError):
        return False
    message = str(error).lower()
    return any(marker in message for marker in _TRANSIENT_INTERNAL_DB_MARKERS)


def retry_internal_db_operation(operation: Callable[[], T]) -> T:
    """Run `operation`, and retry it with backoff while reaching PostHog's own database fails
    transiently.

    An activity that reads our database at its start fails through no fault of its own when the
    host briefly stops resolving or refuses a connection, and each failed attempt reports an
    exception nobody can action. Absorb the blip here, so only an exhausted budget reaches error
    tracking, where it describes a database that is really unreachable.

    `posthog.temporal.common.utils.retry_on_db_connection_drop` covers the neighboring case of a
    stale pooled connection, which one immediate retry on a fresh connection resolves. A connect
    failure needs the delay as well, because the name or the port has to become reachable first.

    Pass a zero-arg callable that produces the result, so a retry issues a fresh query:

        schema = retry_internal_db_operation(lambda: ExternalDataSchema.objects.get(id=schema_id))
    """
    attempt = 0

    while True:
        attempt += 1
        try:
            return operation()
        except Exception as e:
            if attempt >= _INTERNAL_DB_MAX_ATTEMPTS or not is_transient_internal_db_error(e):
                raise
            # A failed attempt can leave a broken connection in this worker's pool, so evict it
            # and let the next attempt reconnect.
            close_stale_db_connections()
            LOGGER.warning(
                f"Transient failure reaching PostHog's database (attempt {attempt}/{_INTERNAL_DB_MAX_ATTEMPTS}), retrying",
                exc_info=e,
            )
            time.sleep(2**attempt)


def with_internal_db_retries(fn: Callable[P, T]) -> Callable[P, T]:
    """Decorator form of `retry_internal_db_operation`, for an activity whose whole body is
    idempotent work against PostHog's own database. Stack it under `@activity.defn`:

        @activity.defn
        @with_internal_db_retries
        def my_activity(inputs: MyInputs) -> None: ...

    An activity that also does expensive work of its own, such as an S3 listing or an extraction,
    wraps its individual queries with `retry_internal_db_operation` instead, so a blip on a late
    write does not repeat the work before it.
    """

    @wraps(fn)
    def inner(*args: P.args, **kwargs: P.kwargs) -> T:
        return retry_internal_db_operation(lambda: fn(*args, **kwargs))

    return inner


# 10 mins buffer to avoid deleting files Clickhouse may be reading
S3_DELETE_TIME_BUFFER = 600

# A zombie compaction+vacuum pass (a heartbeat-timed-out activity attempt still running) can keep
# deleting source files for as long as its own rewrite takes - documented up to ~45s for a
# fragmented table in core/delta/maintenance.py, before vacuum even starts - which can outlive a
# single retry. Bound the retries with backoff instead, mirroring _purge_s3_prefix's approach to
# the same class of race. 6 attempts gives ~62s of cumulative backoff (2+4+8+16+32s), comfortably
# past that documented worst case; 4 attempts (~14s) wasn't.
_COPY_FILES_MAX_ATTEMPTS = 6

# A recursive delete is idempotent (a folder already gone is the outcome it wanted), so retrying the
# whole delete after a throttling response is as safe as retrying one call. 4 attempts gives ~14s of
# cumulative backoff (2+4+8s), the same budget `_purge_s3_prefix` uses against the same condition.
_DELETE_FOLDER_MAX_ATTEMPTS = 4

# The longest time one publish is expected to take between its scan for old timestamped folders and
# its pointer write. A publish that takes longer can leave a folder for the daily scan.
_FOLDER_SCAN_SETTLE_SECONDS = 3600
_FOLDER_SCAN_INTERVAL_SECONDS = 24 * 3600


def is_posthog_team(team_id: int) -> bool:
    DEBUG: bool = get_from_env("DEBUG", False, type_cast=str_to_bool)
    if DEBUG:
        return True

    region = get_from_env("CLOUD_DEPLOYMENT", optional=True)
    return (region == "EU" and team_id == 1) or (region == "US" and team_id == 2)


def _unread_long_enough(stopped_being_active: Optional[datetime]) -> bool:
    """Whether a slot that stopped being the pointer at `stopped_being_active` can be rewritten: every
    read of it started before that instant, and none runs longer than the buffer."""
    if stopped_being_active is None:
        return False
    return (datetime.now(UTC) - stopped_being_active).total_seconds() >= S3_DELETE_TIME_BUFFER


def _folder_scan_window(table_folder_uri: str, at: datetime) -> int:
    """The daily window `at` falls in. The window boundary differs for each table, so the daily scans
    of all tables do not start at the same time."""
    offset = zlib.crc32(table_folder_uri.encode()) % _FOLDER_SCAN_INTERVAL_SECONDS
    return int((at.timestamp() + offset) // _FOLDER_SCAN_INTERVAL_SECONDS)


def _timestamped_folder_scan_due(
    pointer_history: Optional[QueryFolderPointerHistory],
    existing_queryable_folder: Optional[str],
    table_folder_uri: str,
    slot_names: tuple[str, ...],
) -> bool:
    """Whether a publish into a slot must look for old timestamped folders of this table.

    A table that stays on its slots has none, so the listing of the job folder finds nothing to
    delete. The record shows when a timestamped folder was last the pointer, or when a pointer move
    was last missed. From that instant the scan runs on each publish, until one publish scanned at
    least `S3_DELETE_TIME_BUFFER` after it, which is the first scan that can delete the folder.

    The record cannot show a folder that a failed publish left behind, or a delete that failed. One
    scan in each daily window finds those: the first publish of a window always scans.
    """
    if pointer_history is None or pointer_history.active_since is None or pointer_history.history_since is None:
        return True
    if existing_queryable_folder not in slot_names or pointer_history.active != existing_queryable_folder:
        return True
    last_unsettled = max(
        pointer_history.history_since, pointer_history.non_slot_active_until or pointer_history.history_since
    )
    settled_after = last_unsettled + timedelta(seconds=S3_DELETE_TIME_BUFFER + _FOLDER_SCAN_SETTLE_SECONDS)
    if pointer_history.active_since < settled_after:
        return True
    return _folder_scan_window(table_folder_uri, datetime.now(UTC)) != _folder_scan_window(
        table_folder_uri, pointer_history.active_since
    )


async def copy_s3_file(s3: "S3FileSystem", source: str, destination: str, size: Optional[int]) -> None:
    """Copy one object to a known destination key, with one CopyObject when the size allows it.

    `_cp_file` reads the size of the source with a HEAD to select between a single CopyObject and
    the multipart copy. A caller that has the size from the Delta log or from a listing passes it,
    and a file at or below the s3fs managed-copy threshold then costs one request. CopyObject copies
    the full object, so a wrong size cannot change the bytes that arrive.
    """
    if size is not None and size <= MANAGED_COPY_THRESHOLD:
        try:
            await s3._copy_basic(source, destination)
            return
        except FileNotFoundError:
            raise
        except OSError as e:
            if _is_s3_throttling_error(e):
                raise
            # Object stores do not agree on the error for a source that is gone: S3 answers
            # NoSuchKey, others answer with an invalid-argument error. The copy below reads the
            # source first, so it raises the error the caller's retry loop expects.
    await s3._cp_file(source, destination)


async def _list_query_folder_files(s3: "S3FileSystem", folder_uri: str) -> dict[str, str]:
    """Map each file under `folder_uri` from its folder-relative path to its full `s3://` URI.

    Recursive because a partitioned table keeps its parquet files under `key=value/` subfolders,
    which the copy step mirrors into the query folder.
    """
    parent_uri, _, folder_name = folder_uri.rstrip("/").rpartition("/")
    try:
        # A flat listing with no delimiter, not `_find`. `_find` sends the same requests, but then it
        # builds a directory entry for each parent folder with a list-membership check per entry. That
        # work is quadratic in the number of partition folders, and it runs on the loader's event loop.
        # For a table with hundreds of thousands of partitions, it stopped the loop for many minutes, so
        # the consumer could not renew its leases or end its open queue transaction.
        entries = await s3._lsdir(parent_uri, delimiter="", prefix=f"{folder_name}/")
    except FileNotFoundError:
        return {}
    prefix = folder_uri.split("://", 1)[-1].rstrip("/") + "/"
    files: dict[str, str] = {}
    for entry in entries:
        if entry.get("type") == "directory":
            continue
        key = str(entry["Key"]).split("://", 1)[-1]
        if key.startswith(prefix):
            files[key[len(prefix) :]] = f"s3://{key}"
    return files


async def _pick_standby_slot(
    s3: "S3FileSystem",
    s3_folder_for_job: str,
    normalized_table_name: str,
    existing_queryable_folder: Optional[str],
    pointer_history: Optional[QueryFolderPointerHistory],
    log: Callable[..., Awaitable[None]],
) -> Optional[tuple[str, dict[str, str]]]:
    """The slot to reconcile and what it holds, or None when every slot may still be read.

    Candidates are tried from the one that stopped being the pointer longest ago. A slot is usable
    when it is empty (no prefix in S3, so nothing can be reading it) or when it stopped being the
    pointer at least `S3_DELETE_TIME_BUFFER` ago. A slot with no pointer record is treated as unread
    since the record began; with no record at all, only an empty slot is usable.

    A slot that the record shows as the pointer within the buffer is not listed: it held a generation
    moments ago, so the listing could only confirm that it is not usable.
    """
    slot_names = query_folder_slot_names(f"{normalized_table_name}__query")
    recorded_active = pointer_history.active if pointer_history is not None else None
    candidates = [name for name in slot_names if name not in (existing_queryable_folder, recorded_active)]

    def stopped_at(name: str) -> Optional[datetime]:
        return pointer_history.stopped_being_active(name) if pointer_history is not None else None

    candidates.sort(key=lambda name: (stopped_at(name) is None, stopped_at(name) or datetime.min.replace(tzinfo=UTC)))
    for name in candidates:
        if (
            pointer_history is not None
            and name in pointer_history.inactive_since
            and not _unread_long_enough(stopped_at(name))
        ):
            await log(f"Standby query folder {name} stopped being read at {stopped_at(name)}, too recent to rewrite")
            continue
        listed = await _list_query_folder_files(s3, f"{s3_folder_for_job}/{name}")
        if not listed or _unread_long_enough(stopped_at(name)):
            await log(f"Reconciling standby query folder {name} holding {len(listed)} files")
            return name, listed
        await log(f"Standby query folder {name} stopped being read at {stopped_at(name)}, too recent to rewrite")
    await log("No query folder slot is safe to rewrite; falling back to a fresh timestamped folder")
    return None


async def _delete_stale_standby_files(
    s3: "S3FileSystem",
    stale_files: list[str],
    log: Callable[..., Awaitable[None]],
) -> None:
    """Remove files from the standby that are not in the live set.

    Unlike the old-folder cleanup, this is not best effort: the caller repoints readers at this
    folder next, and a leftover file would make the glob return rows twice. A failure here raises so
    the pointer stays on the current folder and the next sync reconciles again.
    """
    delete_attempt = 0
    while True:
        delete_attempt += 1
        try:
            await s3._rm(stale_files)
            return
        except FileNotFoundError:
            # Already gone, which is the state this delete wanted.
            return
        except Exception as e:
            if _is_s3_throttling_error(e) and delete_attempt < _DELETE_FOLDER_MAX_ATTEMPTS:
                await log(
                    f"S3 throttled the delete of stale standby files (attempt "
                    f"{delete_attempt}/{_DELETE_FOLDER_MAX_ATTEMPTS}), retrying: {e}",
                    level="error",
                )
                await asyncio.sleep(2**delete_attempt)
                continue
            raise S3OperationError("remove stale files from this table's standby query folder", e)


async def prepare_s3_files_for_querying(
    folder_path: str,
    table_name: str,
    file_uris: list[str],
    use_timestamped_folders: bool = True,
    existing_queryable_folder: Optional[str] = None,
    preserve_table_name_casing: Optional[bool] = False,
    delete_existing: bool = True,
    logger: Optional[FilteringBoundLogger] = None,
    refresh_file_uris: Optional[Callable[[], Awaitable[list[str]]]] = None,
    double_buffer: bool = False,
    pointer_history: Optional[QueryFolderPointerHistory] = None,
    file_sizes: Optional[Mapping[str, int]] = None,
) -> str:
    """Publish the table's live parquet files into a folder readers glob, and return that folder's name.

    The caller repoints `DataWarehouseTable.queryable_folder` at the returned folder afterwards, so a
    folder this function returns must be complete: S3 has no multi-object atomic update, so a
    reader glob over a half-written folder sees missing or duplicated rows.

    Default path: a fresh `<table>__query_<ts>_<uuid>` folder receives a copy of every live file, and
    timestamped folders older than `S3_DELETE_TIME_BUFFER` are removed.

    `double_buffer`: the table rotates through `<table>__query_a`, `_b` and `_c`. The standby to
    reconcile is the slot that stopped being the pointer longest ago (per `pointer_history`); it is
    reconciled against the live file set, so a sync copies only the files the standby lacks and
    removes the ones no longer live. The diff is taken against an S3 listing rather than a commit
    range, so a missed sync or a crash mid-reconcile heals on the next pass. A populated slot that
    stopped being the pointer within `S3_DELETE_TIME_BUFFER`, or whose last use is unknown, is not
    touched; the sync falls back to the default path.

    `file_sizes`: the size in bytes of each live file, keyed by its path relative to the table folder,
    as the Delta log records it. A file with a known size at or below the s3fs managed-copy threshold
    is copied with one CopyObject. Without a size, s3fs reads the size with a HEAD of the source
    first. The mapping is read at copy time, so a `refresh_file_uris` that updates it keeps the sizes
    current across a retry.
    """

    async def _log(msg: str, level: Optional[Literal["debug", "error"]] = "debug") -> None:
        if logger:
            if level == "debug":
                await logger.adebug(msg)
            elif level == "error":
                await logger.aerror(msg)

    await _log(
        f"Preparing S3 files for querying for table {table_name} in folder {folder_path}. "
        f"delete_existing={delete_existing}. use_timestamped_folders={use_timestamped_folders}. "
        f"double_buffer={double_buffer}."
    )

    async with aget_s3_client() as s3:
        s3.invalidate_cache()

        normalized_table_name = NamingConvention.normalize_identifier(table_name)

        s3_folder_for_job = f"{settings.BUCKET_URL}/{folder_path}"

        s3_folder_for_schema = (
            f"{s3_folder_for_job}/{table_name}"
            if preserve_table_name_casing is True
            else f"{s3_folder_for_job}/{normalized_table_name}"
        )

        s3_folder_for_querying = f"{normalized_table_name}__query"
        s3_path_for_querying = f"{s3_folder_for_job}/{s3_folder_for_querying}"

        # Relative path -> full URI of what the standby already holds. None means a full copy into a
        # fresh folder, either because double buffering is off or because no slot is safe to touch yet.
        standby_files: Optional[dict[str, str]] = None
        if double_buffer and use_timestamped_folders:
            with post_load_phase("list_standby"):
                standby = await _pick_standby_slot(
                    s3, s3_folder_for_job, normalized_table_name, existing_queryable_folder, pointer_history, _log
                )
                note_post_load_phase(standby_files=len(standby[1]) if standby is not None else None)
            if standby is not None:
                s3_folder_for_querying, standby_files = standby
                s3_path_for_querying = f"{s3_folder_for_job}/{s3_folder_for_querying}"

        if standby_files is None and use_timestamped_folders:
            # Seconds first (the age-based GC below parses them), then a unique suffix:
            # two syncs completing within the same second must not share a folder, or the
            # additive copy below merges two parquet generations into one folder and the
            # s3 glob read returns duplicate rows.
            folder_suffix = f"{int(datetime.now().timestamp())}_{uuid4().hex[:8]}"
            s3_path_for_querying = f"{s3_path_for_querying}_{folder_suffix}"
            s3_folder_for_querying = f"{s3_folder_for_querying}_{folder_suffix}"

        scan_for_old_folders = (
            standby_files is None
            or pointer_history is None
            or _timestamped_folder_scan_due(
                pointer_history,
                existing_queryable_folder,
                f"{s3_folder_for_job}/{normalized_table_name}",
                query_folder_slot_names(f"{normalized_table_name}__query"),
            )
        )

        files_to_delete: list[str] = []
        if delete_existing:
            if use_timestamped_folders and not scan_for_old_folders:
                await _log(f"No timestamped query folder is on record for table {normalized_table_name}; scan skipped")
            elif use_timestamped_folders:
                # Match only directories belonging to this specific table.
                # Keys may be bare folder names or full paths, so use (?:^|.+/) to handle both.
                # The uniqueness suffix is optional so folders created before it existed still match.
                # The a/b slot folders end in a letter, so this pattern never selects them.
                query_folder_pattern = re.compile(
                    rf"(?:^|.+/){re.escape(normalized_table_name)}\_\_query\_(\d+)(?:_[0-9a-f]{{8}})?\/?$"
                )

                try:
                    all_files = await s3._ls(s3_folder_for_job, detail=True)
                except FileNotFoundError:
                    # First materialization for this table/model: the job folder has no
                    # prior content in S3 yet, so there's nothing to clean up.
                    all_files = []
                all_file_values = all_files.values() if isinstance(all_files, dict) else all_files
                directories = [f["Key"] for f in all_file_values if f["type"] == "directory"]

                timestamped_query_folders: list[tuple[str, int]] = []
                for directory in directories:
                    match = query_folder_pattern.match(directory)
                    if match:
                        timestamped_query_folders.append((directory, int(match.group(1))))

                timestamped_query_folders.sort(key=lambda x: x[1])
                total_dirs = len(timestamped_query_folders)
                await _log(
                    f"Found {len(directories)} existing directories; "
                    f"{total_dirs} match query folders for table {normalized_table_name}"
                )

                for index, directory in enumerate(timestamped_query_folders):
                    directory_path, directory_timestamp = directory
                    directory_name = directory_path.rstrip("/").split("/")[-1]
                    if existing_queryable_folder:
                        if existing_queryable_folder == directory_name:
                            await _log(f"Skipping deletion of existing querying folder: {directory_path}")
                            continue
                    else:
                        if index == total_dirs - 1:
                            await _log(f"Skipping deletion of most recent query folder: {directory_path}")
                            continue

                    try:
                        if (datetime.now().timestamp() - directory_timestamp) >= S3_DELETE_TIME_BUFFER:
                            files_to_delete.append(directory_path)

                        old_query_folder = f"{s3_folder_for_job}/{normalized_table_name}__query"
                        if await s3._exists(old_query_folder):
                            files_to_delete.append(old_query_folder)
                    except Exception as e:
                        await _log(f"Error while checking old query folders: {e}", level="error")
                        capture_exception(e)
            else:
                if await s3._exists(s3_path_for_querying):
                    files_to_delete.append(s3_path_for_querying)

        def relative_path(file: str) -> str:
            return file.replace(f"{s3_folder_for_schema}/", "")

        # A file a prior attempt already copied is not retried: a retry only has to cover whatever
        # that attempt's failure left undone, and skipping the rest keeps a retry from multiplying
        # request load against a store that a connection or throttling error already told us is
        # struggling.
        copied_files: set[str] = set()

        def pending_copies() -> list[str]:
            if standby_files is None:
                files = list(file_uris)
            else:
                files = [file for file in file_uris if relative_path(file) not in standby_files]
            return [file for file in files if file not in copied_files]

        # Copy files concurrently with limited concurrency to avoid overwhelming S3
        semaphore = asyncio.Semaphore(50)
        # Cleared at the start of each attempt. Lets a copy that has not yet taken the semaphore
        # bail out once another copy in the same attempt has already failed, instead of making a
        # network call this attempt has already decided to retry. A copy already past this check
        # keeps running: cancelling it mid-copy risks orphaning a large file's in-progress
        # multipart upload (see the comment on the gather call below).
        abort_remaining_copies = asyncio.Event()

        async def copy_file(file: str) -> None:
            async with semaphore:
                if abort_remaining_copies.is_set():
                    raise _CopySkippedError(file)
                # _cp_file() copies a single known source to a known destination key directly.
                # The generic _copy() also globs the source and probes whether the destination
                # is a directory, each requiring its own S3 ListObjectsV2 call — with hundreds of
                # files copied concurrently, that multiplies into enough LIST traffic to trigger
                # S3's SlowDown rate limiting on the destination prefix.
                relative = relative_path(file)
                size = file_sizes.get(relative) if file_sizes is not None else None
                try:
                    await copy_s3_file(s3, file, f"{s3_path_for_querying}/{relative}", size)
                except BaseException:
                    abort_remaining_copies.set()
                    raise
                copied_files.add(file)

        import deltalake.exceptions  # noqa: PLC0415 — keeps the heavy deltalake dep off this module's top-level import path

        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (  # noqa: PLC0415 — keeps the heavy deltalake dep off this module's top-level import path
            is_transient_object_store_error,
        )
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops import (  # noqa: PLC0415 — keeps the heavy deltalake dep off this module's top-level import path
            is_object_store_permission_denied,
        )

        def _is_batch_error_retryable(error: BaseException) -> bool:
            if isinstance(error, FileNotFoundError):
                return refresh_file_uris is not None
            if is_object_store_permission_denied(error):
                return False
            return (
                is_transient_object_store_error(error)
                or _is_s3_throttling_error(error)
                or isinstance(error, PermissionError)
            )

        def _pick_batch_error(errors: list[BaseException]) -> BaseException:
            # A batch can fail with a mix of error kinds across its files. Pick the one that
            # decides the whole attempt's outcome the same way a single-file batch would: a
            # permission denial or other non-transient error must fail (or refresh) immediately
            # regardless of what else is in the batch, and a vanished file takes the refresh path
            # ahead of a plain transient blip, since only the refresh path can resolve it.
            not_retryable = [error for error in errors if not _is_batch_error_retryable(error)]
            if not_retryable:
                return not_retryable[0]
            file_not_found = [error for error in errors if isinstance(error, FileNotFoundError)]
            return (file_not_found or errors)[0]

        attempt = 0
        while True:
            attempt += 1
            files_to_copy = pending_copies()
            abort_remaining_copies.clear()
            await _log(f"Copying {len(files_to_copy)} of {len(file_uris)} files to {s3_path_for_querying}")
            try:
                with post_load_phase("copy_files"):
                    note_post_load_phase(files_copied=len(files_to_copy), live_files=len(file_uris))
                    # return_exceptions lets every started copy run to completion instead of being
                    # cancelled mid-flight, which could orphan a large file's in-progress multipart
                    # upload (see copy_file). abort_remaining_copies bounds how long that takes
                    # during a sustained outage: a copy that has not yet started skips its network
                    # call once another copy in this attempt has already failed.
                    results = await asyncio.gather(*[copy_file(file) for file in files_to_copy], return_exceptions=True)
                    errors = [
                        result
                        for result in results
                        if isinstance(result, BaseException) and not isinstance(result, _CopySkippedError)
                    ]
                    if errors:
                        if len(errors) > 1:
                            error_types = sorted({type(error).__name__ for error in errors})
                            await _log(
                                f"{len(errors)} files failed in attempt {attempt}/{_COPY_FILES_MAX_ATTEMPTS}: "
                                f"{', '.join(error_types)}",
                                level="error",
                            )
                        raise _pick_batch_error(errors)
                break
            except FileNotFoundError as e:
                if refresh_file_uris is None or attempt >= _COPY_FILES_MAX_ATTEMPTS:
                    raise
                # A concurrent compact/vacuum pass on the same Delta table (e.g. a zombie attempt
                # from a heartbeat timeout still running) can physically delete a source file
                # between our listing and this copy. Re-listing picks up wherever that pass left
                # the table; back off first so a still-running pass has time to finish before we
                # retry against it again.
                await _log(
                    f"Source file vanished mid-copy (attempt {attempt}/{_COPY_FILES_MAX_ATTEMPTS}), "
                    f"retrying with a fresh file listing: {e}",
                    level="error",
                )
                await asyncio.sleep(2**attempt)
                try:
                    file_uris = await refresh_file_uris()
                except deltalake.exceptions.TableNotFoundError as refresh_error:
                    # Re-listing reopens the same table mid-race, and can lose it the same way the
                    # copy above did: delta-rs raises this (not FileNotFoundError/OSError) when the
                    # rewrite in progress has left the log segment with zero readable commits for the
                    # moment before its own commit lands. Keep the stale listing so the next attempt's
                    # copy fails the same way and this loop retries the refresh again, instead of the
                    # delta-kernel error escaping uncaught on the first unlucky refresh.
                    await _log(
                        f"Refreshing file listing hit the same table race (attempt "
                        f"{attempt}/{_COPY_FILES_MAX_ATTEMPTS}), retrying: {refresh_error}",
                        level="error",
                    )
            except (OSError, *_TRANSIENT_S3_CONNECTION_EXCEPTIONS) as e:
                if is_object_store_permission_denied(e):
                    # An explicit AccessDenied/lacked-privileges response is never a race - every
                    # retry would repeat the same refused call, so fail on the first attempt.
                    raise S3OperationError("copy this table's files into its query folder", e)
                # s3fs wraps a CopyObject/PutObject 5xx (e.g. S3's InternalError, already retried to
                # exhaustion at the boto layer) as a plain OSError. That's a blip on S3's side, not a
                # bug here - retry the copies still pending with backoff before giving up. Each copy
                # is idempotent, so a file this attempt already finished is not retried.
                # A connection that aiobotocore's own retries gave up on (a refused/unreachable
                # endpoint, a stalled read, a response that broke off mid-read) can surface as a
                # bare ConnectionError or HTTPClientError. _TRANSIENT_S3_CONNECTION_EXCEPTIONS above
                # covers which of those subclasses do not subclass OSError, and so need this branch
                # to reach is_transient_object_store_error below.
                # A bare PermissionError is included too: AWS omits the error code from a HeadObject
                # response body, so s3fs's _cp_file (which HEADs the destination) raises the same
                # PermissionError("Forbidden") for a brief credential-resolution race as it does for a
                # genuine denial (is_object_store_permission_denied only catches the latter, via an
                # explicit code). _purge_s3_prefix retries this same ambiguous case for the same
                # reason - see _is_retryable_purge_error.
                if attempt >= _COPY_FILES_MAX_ATTEMPTS or not (
                    is_transient_object_store_error(e) or _is_s3_throttling_error(e) or isinstance(e, PermissionError)
                ):
                    # Either the failure needs a human (denied permissions, a storage backend with no
                    # free space) or the retries ran out. Both leave the raw s3fs message, so re-raise
                    # as the typed error that names the operation without the bucket and key.
                    raise S3OperationError("copy this table's files into its query folder", e)
                await _log(
                    f"Transient S3 error while copying files (attempt {attempt}/{_COPY_FILES_MAX_ATTEMPTS}), "
                    f"retrying: {e}",
                    level="error",
                )
                await asyncio.sleep(2**attempt)

        if standby_files is not None:
            live_relative_paths = {relative_path(file) for file in file_uris}
            stale_files = [uri for relative, uri in standby_files.items() if relative not in live_relative_paths]
            if stale_files:
                await _log(f"Removing {len(stale_files)} files no longer live from {s3_path_for_querying}")
                with post_load_phase("remove_stale_files"):
                    note_post_load_phase(files_removed=len(stale_files))
                    await _delete_stale_standby_files(s3, stale_files, _log)

        # Delete existing files after copying new ones
        if delete_existing and files_to_delete:
            await _log(f"Deleting {len(files_to_delete)} old query folders")

            async def delete_folder(file: str) -> None:
                async with semaphore:
                    delete_attempt = 0
                    while True:
                        delete_attempt += 1
                        try:
                            await s3._rm(file, recursive=True)
                            return
                        except FileNotFoundError:
                            # The folder is already gone: another sync's cleanup pass took it, or an
                            # earlier attempt of this one deleted it and lost the response. That is
                            # the outcome this delete wanted, so there is nothing to report.
                            await _log(f"Old query folder was already deleted: {file}")
                            return
                        except Exception as e:
                            if _is_s3_throttling_error(e) and delete_attempt < _DELETE_FOLDER_MAX_ATTEMPTS:
                                await _log(
                                    f"S3 throttled the delete of old query folder {file} (attempt "
                                    f"{delete_attempt}/{_DELETE_FOLDER_MAX_ATTEMPTS}), retrying: {e}",
                                    level="error",
                                )
                                await asyncio.sleep(2**delete_attempt)
                                continue

                            await _log(f"Error while deleting old query folder {file}: {e}", level="error")
                            # Throttling that outlasted the retry budget is no longer a blip that
                            # clears on its own, so it is reported even though the classifier
                            # treats a single throttled response as transient.
                            if _is_s3_throttling_error(e) or not (
                                _is_transient_s3_connection_error(e) or is_transient_object_store_error(e)
                            ):
                                capture_exception(S3OperationError("delete an old query folder for this table", e))
                            # Cleanup stays best effort: the folder is timestamped, so the age-based
                            # GC above picks it up on a later sync. Failing the sync over it would
                            # throw away a load that has already landed.
                            return

            with post_load_phase("delete_old_folders"):
                note_post_load_phase(folders_deleted=len(files_to_delete))
                await asyncio.gather(*[delete_folder(file) for file in files_to_delete])

        await _log(f"Returning S3 folder for querying: {s3_folder_for_querying}")

    return s3_folder_for_querying
