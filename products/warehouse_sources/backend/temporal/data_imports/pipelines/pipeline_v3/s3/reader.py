import threading
from collections.abc import Callable
from typing import Any

import aiohttp
import pyarrow as pa
import structlog
import pyarrow.compute as pc
import pyarrow.parquet as pq
import botocore.exceptions
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from products.data_warehouse.backend.facade.api import get_s3_client
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    TransientObjectStoreError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops import (
    OBJECT_STORE_TRANSIENT_MESSAGE,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3.common import strip_s3_protocol

logger = structlog.get_logger(__name__)

# One synchronous client for every read this process makes. A sync `S3FileSystem` runs its I/O on
# fsspec's own long-lived loop thread, so it is safe to share across the loader's worker threads and
# across the short-lived event loops `async_to_sync` spins up. Building one costs an aiobotocore
# client and credential resolution, which is why it is not rebuilt per batch.
_shared_lock = threading.Lock()
_shared_s3: Any = None


def _get_shared_s3() -> Any:
    global _shared_s3
    s3 = _shared_s3
    if s3 is None:
        with _shared_lock:
            if _shared_s3 is None:
                _shared_s3 = get_s3_client(skip_instance_cache=True)
            s3 = _shared_s3
    return s3


def _discard_shared_s3(s3: Any) -> None:
    global _shared_s3
    with _shared_lock:
        if _shared_s3 is s3:
            _shared_s3 = None


def _read_table(s3: Any, path: str) -> pa.Table:
    with s3.open(path, "rb") as f:
        return pq.read_table(f)


def _first_non_null(column: pa.ChunkedArray) -> pa.Array | None:
    # A slice, not a Python value: a string column can hold bytes that do not decode as UTF-8.
    for chunk in column.chunks:
        if chunk.null_count == len(chunk):
            continue
        index = pc.index(chunk.is_valid(), True).as_py()
        if index != -1:
            return chunk.slice(index, 1)
    return None


def _all_null_columns(row_group: pq.RowGroupMetaData) -> set[str]:
    """Top-level columns that the row group statistics show as null in each row."""
    all_null: set[str] = set()
    seen: set[str] = set()
    for index in range(row_group.num_columns):
        column = row_group.column(index)
        path = column.path_in_schema
        if path in seen:
            # A nested leaf can share a dotted path with a top-level column. Read both.
            all_null.discard(path)
            continue
        seen.add(path)
        statistics = column.statistics
        if statistics is not None and statistics.null_count == row_group.num_rows:
            all_null.add(path)
    return all_null


def _read_first_values(s3: Any, path: str) -> pa.Table:
    with s3.open(path, "rb") as f:
        parquet_file = pq.ParquetFile(f)
        schema = parquet_file.schema_arrow
        pending = [field.name for field in schema if pa.types.is_string(field.type)]
        first_values: dict[str, pa.Array] = {}
        for index in range(parquet_file.num_row_groups):
            if not pending:
                break
            all_null = _all_null_columns(parquet_file.metadata.row_group(index))
            columns = [name for name in pending if name not in all_null]
            if not columns:
                continue
            row_group = parquet_file.read_row_group(index, columns=columns)
            for name in columns:
                value = _first_non_null(row_group.column(name))
                if value is not None:
                    first_values[name] = value
                    pending.remove(name)
    return pa.table(
        [first_values[field.name] if field.name in first_values else pa.nulls(1, type=field.type) for field in schema],
        schema=schema,
    )


def _is_transient_s3_read_error(exc: BaseException) -> bool:
    # aiobotocore streams the GetObject body straight from aiohttp. A connection the remote end
    # drops mid-read, or a read that times out, gets aiobotocore's own translation into a plain
    # botocore HTTPClientError/ConnectionError (aiobotocore/response.py's StreamingBody.read()).
    # SSLError is a ConnectionError subclass but usually means a bad certificate, not a blip, so
    # it is excluded here too, matching s3/writer.py's _is_transient_s3_write_error. aiohttp's
    # ClientPayloadError is not a ClientConnectionError subclass, so aiobotocore never translates
    # it; it reaches here raw instead.
    if isinstance(exc, botocore.exceptions.SSLError):
        return False
    if isinstance(exc, botocore.exceptions.HTTPClientError | botocore.exceptions.ConnectionError):
        return True
    return isinstance(exc, aiohttp.ClientPayloadError)


def _log_transient_read_retry(retry_state: RetryCallState) -> None:
    # Mirrors the "parquet_read_client_rebuilt" log below for the same kind of recovery, so a
    # worsening S3/network problem is visible before it starts failing whole batches.
    exception = retry_state.outcome.exception() if retry_state.outcome else None
    logger.warning(
        "parquet_read_retrying",
        s3_path=retry_state.args[-1] if retry_state.args else None,
        attempt=retry_state.attempt_number,
        error=str(exception),
    )


@retry(
    retry=retry_if_exception(_is_transient_s3_read_error),
    # s3fs already retries each range fetch internally for this exact class of error before it
    # ever reaches here, so a failure that does reach here already outlasted that whole budget,
    # which can itself run to several minutes under a sustained read timeout. Giving up once
    # either attempt has run (stop_after_attempt) bounds the count, but a second attempt can still
    # cost as much as the first; stop_after_delay cuts that short once the failure is already slow,
    # so only a failure that was fast the first time around gets the extra attempt.
    stop=stop_after_attempt(2) | stop_after_delay(5),
    wait=wait_exponential_jitter(initial=1, max=10),
    before_sleep=_log_transient_read_retry,
    reraise=True,
)
def _retrying_read(read: Callable[[Any, str], pa.Table], s3: Any, path: str) -> pa.Table:
    return read(s3, path)


# A body that S3 closed early or stopped sending. Only these HTTPClientError subclasses are listed,
# because aiobotocore raises the bare base class for any unexpected send failure, and that failure
# must stay reportable.
_DROPPED_READ_ERRORS = (
    aiohttp.ClientPayloadError,
    botocore.exceptions.ResponseStreamingError,
    botocore.exceptions.ConnectionClosedError,
    botocore.exceptions.ReadTimeoutError,
)


def _with_shared_s3(read: Callable[[Any, str], pa.Table], s3_path: str) -> pa.Table:
    try:
        return _read_with_client_rebuild(read, s3_path)
    except _DROPPED_READ_ERRORS as e:
        # NonReportable, so the batch consumer still retries the batch but a long S3 outage does not
        # open an error tracking issue when the batch uses all of its attempts.
        raise TransientObjectStoreError(OBJECT_STORE_TRANSIENT_MESSAGE) from e


def _read_with_client_rebuild(read: Callable[[Any, str], pa.Table], s3_path: str) -> pa.Table:
    s3_path_without_protocol = strip_s3_protocol(s3_path)
    s3 = _get_shared_s3()
    try:
        return _retrying_read(read, s3, s3_path_without_protocol)
    except RuntimeError as e:
        # The RuntimeError s3fs raises here is a session whose event loop is gone. A fresh client is
        # the fix, and a single retry keeps a genuine fault from looping.
        if "loop" not in str(e).lower():
            raise
        logger.warning("parquet_read_client_rebuilt", s3_path=s3_path, error=str(e))
        _discard_shared_s3(s3)
        return _retrying_read(read, _get_shared_s3(), s3_path_without_protocol)


def read_parquet(s3_path: str) -> pa.Table:
    logger.debug("reading_parquet", s3_path=s3_path)

    table = _with_shared_s3(_read_table, s3_path)

    logger.debug("parquet_read_success", s3_path=s3_path, row_count=table.num_rows)

    return table


def read_parquet_first_values(s3_path: str) -> pa.Table:
    """One row with the file's schema: the first non-null value of each string column, null elsewhere.

    For a caller that only needs to tell a JSON string column from a plain one, which is decided by
    the first non-null value. Reads the footer, then the string columns of each row group until each
    has a value, and skips a column chunk that the statistics show as all null. The rows of the file
    are not loaded.
    """
    logger.debug("reading_parquet_first_values", s3_path=s3_path)

    return _with_shared_s3(_read_first_values, s3_path)


def list_parquet_files(data_folder: str) -> list[str]:
    s3 = _get_shared_s3()
    folder_without_protocol = strip_s3_protocol(data_folder)

    try:
        files = s3.ls(folder_without_protocol)
        parquet_files = [f"s3://{f}" for f in files if f.endswith(".parquet")]
        parquet_files.sort()

        logger.debug("list_parquet_files", data_folder=data_folder, file_count=len(parquet_files))

        return parquet_files
    except FileNotFoundError:
        logger.debug("data_folder_not_found", data_folder=data_folder)
        return []
