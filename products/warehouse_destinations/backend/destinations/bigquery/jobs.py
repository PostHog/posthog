import asyncio
from contextlib import suppress
from time import monotonic
from typing import IO, cast, overload
from uuid import uuid4

import requests
import structlog
from google.api_core.exceptions import (
    BadGateway,
    BadRequest,
    Conflict,
    DeadlineExceeded,
    Forbidden,
    GatewayTimeout,
    GoogleAPICallError,
    InternalServerError,
    NotFound,
    RetryError,
    ServiceUnavailable,
    TooManyRequests,
)
from google.api_core.retry import Retry
from google.auth.exceptions import TransportError
from google.cloud import bigquery
from google.cloud.bigquery.table import RowIterator
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry as HTTPRetry

from posthog.dataclasses import frozen

from ...core.blocking import run_blocking
from ...core.table import TableReference
from ...facade.contracts import WriteDisposition
from ...facade.destinations.bigquery import BigQueryError, BigQueryLoadResult, BigQueryScalarParameter
from .sdk import call_sdk, has_reason, is_impersonation_denied, is_quota_exceeded
from .table import BigQueryField, BigQueryTable

# The SDK raises RetryError when its own retries run out. Whether a request is safe to repeat depends on the operation.
_TRANSIENT_REQUEST_ERRORS = (
    RetryError,
    TooManyRequests,
    InternalServerError,
    BadGateway,
    ServiceUnavailable,
    GatewayTimeout,
    DeadlineExceeded,
    ConnectionError,
    TimeoutError,
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
    TransportError,
)

type _SDKJob = bigquery.LoadJob | bigquery.CopyJob | bigquery.QueryJob

_WRITE_DISPOSITIONS: dict[WriteDisposition, str] = {
    "append": bigquery.WriteDisposition.WRITE_APPEND,
    "overwrite": bigquery.WriteDisposition.WRITE_TRUNCATE,
}

# The runner needs control between failed status requests to enforce the query start timeout.
_SINGLE_REQUEST = Retry(predicate=lambda _: False)
_REPLAYABLE_REASONS = frozenset(
    {
        "backendError",
        "badGateway",
        "internalError",
        "jobBackendError",
        "jobInternalError",
        "jobRateLimitExceeded",
        "quotaExceeded",
        "rateLimitExceeded",
    }
)


class BigQueryQuotaExceededError(Exception):
    """Exception raised when a BigQuery quota is exceeded.

    This error indicates that we have been exporting too much data and need to
    slow down. This error is retryable.
    """

    code = 403  # BigQuery reports quota errors as 403 Forbidden.

    def __init__(self, message: str) -> None:
        super().__init__(f"A BigQuery quota has been exceeded. Error: {message}")


class StartQueryTimeoutError(TimeoutError):
    """Exception raised when a query takes too long to start."""

    def __init__(self, query_id: str | None, timeout: float) -> None:
        error_msg = f"Query still in 'PENDING' state after {timeout} seconds; timing out."
        if query_id is not None:
            error_msg += f" Query ID: {query_id}"
        super().__init__(error_msg)


def _is_transient_request_error(err: Exception) -> bool:
    if isinstance(err, RetryError) and isinstance(err.cause, Exception):
        return _is_transient_request_error(err.cause)
    if isinstance(err, Forbidden):
        return is_quota_exceeded(err) or has_reason(err, "rateLimitExceeded")
    if isinstance(err, BigQueryQuotaExceededError):
        return True
    return isinstance(err, _TRANSIENT_REQUEST_ERRORS) and not is_impersonation_denied(err)


def _is_missing_upload(err: Exception) -> bool:
    return isinstance(err, BadRequest) and "matched no files" in str(err)


def _get_retry_delay(attempt: int, err: Exception) -> float:
    delay: float = 2 ** min(attempt, 5)
    if isinstance(err, GoogleAPICallError) and isinstance(err.response, requests.Response):
        if retry_after := err.response.headers.get("Retry-After"):
            with suppress(InvalidHeader, ValueError):
                return max(delay, HTTPRetry().parse_retry_after(retry_after))

    return delay


def _build_parquet_load_config(
    schema: tuple[BigQueryField, ...] | None, disposition: WriteDisposition
) -> bigquery.LoadJobConfig:
    config = bigquery.LoadJobConfig(
        source_format=bigquery.SourceFormat.PARQUET,
        create_disposition=bigquery.CreateDisposition.CREATE_NEVER,
        write_disposition=_WRITE_DISPOSITIONS[disposition],
    )
    if schema is not None:
        config.schema = [field.to_destination_field() for field in schema]
        opts = bigquery.ParquetOptions()
        opts.enable_list_inference = True
        config.parquet_options = opts
    else:
        config.autodetect = True
        # A Parquet decimal with scale above 9 cannot fit in NUMERIC.
        config.decimal_target_types = [
            bigquery.enums.DecimalTargetType.NUMERIC,
            bigquery.enums.DecimalTargetType.BIGNUMERIC,
        ]
        if disposition == "append":
            # BigQuery rejects schema update options on a truncating load.
            config.schema_update_options = [bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION]
    return config


@frozen
class ParquetLoad:
    file: IO[bytes]
    destination: BigQueryTable
    write_disposition: WriteDisposition
    poll_interval: float
    schema: tuple[BigQueryField, ...] | None

    @property
    def location(self) -> str | None:
        return self.destination.location


@frozen
class TableCopy:
    source: BigQueryTable
    destination: BigQueryTable | TableReference
    write_disposition: WriteDisposition
    poll_interval: float = 1.0

    @property
    def location(self) -> str | None:
        if isinstance(self.destination, BigQueryTable) and self.destination.location is not None:
            return self.destination.location
        return self.source.location


@frozen
class Query:
    """A query that stays PENDING past start_query_timeout raises StartQueryTimeoutError.
    Set max_results to zero to wait for completion without downloading rows.
    """

    sql: str
    start_query_timeout: float = 15 * 60
    poll_interval: float = 0.5
    max_results: int | None = 0
    parameters: tuple[BigQueryScalarParameter, ...] = ()
    location: str | None = None


type _JobInput = ParquetLoad | TableCopy | Query


class BigQueryJobRunner:
    def __init__(
        self,
        client: bigquery.Client,
        logger: structlog.stdlib.BoundLogger,
        external_logger: structlog.stdlib.BoundLogger,
    ) -> None:
        self._client = client
        self.logger = logger
        self.external_logger = external_logger

    @overload
    async def run(self, job: ParquetLoad, *, allow_replay: bool) -> BigQueryLoadResult: ...
    @overload
    async def run(self, job: TableCopy, *, allow_replay: bool) -> None: ...
    @overload
    async def run(self, job: Query, *, allow_replay: bool) -> RowIterator: ...
    async def run(self, job: _JobInput, *, allow_replay: bool) -> BigQueryLoadResult | RowIterator | None:
        start_query_timeout = job.start_query_timeout if isinstance(job, Query) else None
        attempt = 0
        while True:
            job_id = uuid4().hex
            submitted_at = monotonic()
            sdk_job = await self._submit(job_id, job)
            await self._wait(sdk_job, job.poll_interval, submitted_at, start_query_timeout)

            # The SDK caches the exception from status.errorResult when the job reaches DONE.
            error = sdk_job.exception()
            if error is None:
                break

            reason = (sdk_job.error_result or {}).get("reason")
            retryable = reason in _REPLAYABLE_REASONS or (isinstance(job, ParquetLoad) and _is_missing_upload(error))
            if not allow_replay or not retryable:
                raise error

            await self._wait_before_retry("replay", sdk_job.job_id, attempt, error)
            attempt += 1

        match job:
            case ParquetLoad():
                load_job = cast(bigquery.LoadJob, sdk_job)
                return BigQueryLoadResult(job_id=load_job.job_id, output_rows=load_job.output_rows)
            case TableCopy():
                return None
            case Query():
                return await self._get_query_results(cast(bigquery.QueryJob, sdk_job), job.max_results)

    async def _get_query_results(self, job: bigquery.QueryJob, max_results: int | None) -> RowIterator:
        attempt = 0
        while True:
            try:
                return await run_blocking(job.result, max_results=max_results, job_retry=None)
            except Exception as err:
                if not _is_transient_request_error(err):
                    raise

                await self._wait_before_retry("request", job.job_id, attempt, err)
                attempt += 1

    def _start_job(self, job_id: str, inputs: _JobInput) -> _SDKJob:
        match inputs:
            case ParquetLoad():
                config = _build_parquet_load_config(inputs.schema, inputs.write_disposition)
                return self._client.load_table_from_file(
                    inputs.file,
                    inputs.destination.fully_qualified_name,
                    job_config=config,
                    rewind=True,
                    job_id=job_id,
                    location=inputs.location,
                )
            case TableCopy():
                return self._client.copy_table(
                    inputs.source.fully_qualified_name,
                    inputs.destination.fully_qualified_name,
                    job_config=bigquery.CopyJobConfig(write_disposition=_WRITE_DISPOSITIONS[inputs.write_disposition]),
                    job_id=job_id,
                    location=inputs.location,
                    retry=_SINGLE_REQUEST,
                )
            case Query():
                query_config = bigquery.QueryJobConfig()
                if inputs.parameters:
                    query_config.query_parameters = [
                        bigquery.ScalarQueryParameter(p.name, p.type, p.value) for p in inputs.parameters
                    ]

                return self._client.query(
                    inputs.sql,
                    job_config=query_config,
                    job_id=job_id,
                    location=inputs.location,
                    retry=_SINGLE_REQUEST,
                    job_retry=None,
                )

    async def _submit(self, job_id: str, inputs: _JobInput) -> _SDKJob:
        attempt = 0
        while True:
            try:
                return await run_blocking(self._start_job, job_id, inputs)
            except Conflict:
                # jobs.get can briefly return 404 after jobs.insert has reported a duplicate.
                retry = Retry(predicate=lambda err: isinstance(err, NotFound), timeout=30)
                return await self._recover_job(job_id, inputs, retry)
            except Exception as err:
                if not _is_transient_request_error(err) and not (
                    isinstance(inputs, ParquetLoad) and _is_missing_upload(err)
                ):
                    raise

                await self._wait_before_retry("submission", job_id, attempt, err)

            # The server may have accepted the job before the connection failed. Even after a
            # 404, resubmit with the same ID so a delayed first request cannot apply the write twice.
            try:
                return await self._recover_job(job_id, inputs, _SINGLE_REQUEST)
            except NotFound:
                attempt += 1

    async def _recover_job(self, job_id: str, inputs: _JobInput, retry: Retry) -> _SDKJob:
        attempt = 0
        while True:
            try:
                job = await run_blocking(self._client.get_job, job_id, location=inputs.location, retry=retry)
                break
            except Exception as err:
                if not _is_transient_request_error(err):
                    raise

                await self._wait_before_retry("request", job_id, attempt, err)
                attempt += 1

        expected: type[_SDKJob]
        match inputs:
            case ParquetLoad():
                expected = bigquery.LoadJob
            case TableCopy():
                expected = bigquery.CopyJob
            case Query():
                expected = bigquery.QueryJob

        if not isinstance(job, expected):
            raise BigQueryError(f"BigQuery job {job_id} is not a {expected.__name__}")
        return job

    async def _wait_before_retry(self, phase: str, job_id: str, attempt: int, err: Exception) -> None:
        delay = _get_retry_delay(attempt, err)
        self._log_retry(phase, job_id, attempt, err, delay)
        await asyncio.sleep(delay)

    async def _wait(
        self, job: _SDKJob, poll_interval: float, submitted_at: float, start_query_timeout: float | None
    ) -> None:
        """Poll `job.done()` ourselves so the SDK's `result()` loop cannot retain the upload buffer
        through polling tracebacks until cyclic GC runs.

        Retry transient status errors against the same job so a failed poll cannot duplicate a write.
        """
        attempt = 0
        while True:
            try:
                if await run_blocking(job.done, retry=_SINGLE_REQUEST):
                    return
            except Exception as err:
                if not _is_transient_request_error(err):
                    raise

                delay = _get_retry_delay(attempt, err)
                self._log_retry("poll", job.job_id, attempt, err, delay)
                attempt += 1
            else:
                delay = poll_interval
                attempt = 0

            if start_query_timeout is not None and job.state == "PENDING":
                remaining = start_query_timeout - (monotonic() - submitted_at)
                if remaining <= 0:
                    query_id = job.query_id if isinstance(job, bigquery.QueryJob) else None
                    error = StartQueryTimeoutError(query_id or job.job_id, start_query_timeout)
                    self.external_logger.error(str(error))
                    # Cancellation is best effort. A failure to cancel must not hide the start timeout.
                    try:
                        await call_sdk(job.cancel)
                    except (BigQueryError, TimeoutError) as err:
                        self.external_logger.warning("Failed to cancel query when cleaning up: %s", err)
                    raise error
                delay = min(delay, remaining)

            await asyncio.sleep(delay)

    def _log_retry(self, phase: str, job_id: str, attempt: int, err: Exception, delay: float) -> None:
        code = getattr(err, "code", None)
        self.logger.warning(
            "Retrying BigQuery job %s",
            phase,
            job_id=job_id,
            attempt=attempt,
            backoff=delay,
            error_code=code,
            exc_info=err,
        )
        if phase in ("submission", "replay"):
            if isinstance(err, BigQueryQuotaExceededError) or (isinstance(err, Forbidden) and is_quota_exceeded(err)):
                message = (
                    "BigQuery job quota exceeded. This error will be retried in %d seconds, this is attempt number %d."
                    " It may take several minutes or longer until the quota is restored, as it is restored over the course"
                    " of 24 hours. If this happens frequently, consider contacting Google Cloud support to increase your quota."
                )
            elif _is_missing_upload(err):
                message = (
                    "BigQuery could not find the file we uploaded for a load job."
                    " This is usually a temporary issue on BigQuery's side. The load will be retried in %d"
                    " seconds, this is attempt number %d."
                )
            else:
                message = (
                    "Encountered a service-side issue that will be retried in %d seconds, this is attempt number %d."
                    " These type of errors indicate BigQuery may be under too much load from all sources. You may have"
                    " to check with BigQuery if it keeps happening consistently."
                )
            self.external_logger.warning(
                message, delay, attempt, attempt=attempt, backoff=delay, error_code=code, error=str(err)
            )
