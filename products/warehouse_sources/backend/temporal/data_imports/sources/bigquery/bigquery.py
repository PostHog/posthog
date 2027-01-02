"""BigQuery driver for PostHog's data-warehouse import pipeline.

Everything BigQuery-specific — client lifecycle (service account auth,
optional custom region), schema / primary-key / clustering listing, the
dlt pipeline build (temp-table dance for incremental syncs and views) —
lives on `BigQueryImplementation`. The source-class `BigQuerySource` is
a thin PostHog-layer wrapper that just holds an instance and validates
credentials.
"""

from __future__ import annotations

import math
import time
import typing
import threading
import contextlib
import collections
import collections.abc
import concurrent.futures
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

from django.conf import settings

import pyarrow as pa
import structlog
from asgiref.sync import async_to_sync
from google.api_core.exceptions import (
    BadRequest,
    DeadlineExceeded,
    Forbidden,
    InternalServerError,
    NotFound,
    ServiceUnavailable,
)
from google.api_core.retry import Retry, if_exception_type
from google.auth import (
    credentials as google_auth_credentials,
    impersonated_credentials as google_auth_impersonated_credentials,
)
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import (
    AuthorizedSession,
    Request as GoogleAuthRequest,
)
from google.cloud import bigquery, bigquery_storage
from google.cloud.bigquery.job import QueryJobConfig
from google.cloud.bigquery.retry import DEFAULT_JOB_RETRY, _job_should_retry
from google.cloud.bigquery.table import RowIterator
from google.cloud.bigquery_storage_v1.services.big_query_read.transports.grpc import BigQueryReadGrpcTransport
from google.oauth2 import service_account
from structlog.types import FilteringBoundLogger

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationManager, IntegrationNotFound
from posthog.models.integration import GoogleCloudServiceAccountIntegration
from posthog.models.integration.google_cloud import (
    GOOGLE_SERVICE_ACCOUNT_INVALID_TOKEN_URI_ERROR,
    InvalidGoogleTokenUriError,
    require_google_token_uri,
)

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    normalize_column_name,
    normalize_table_column_names,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import DEFAULT_TABLE_SIZE_BYTES
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
    incremental_type_to_initial_value,
    incremental_type_to_operator,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import UNVERSIONED_API_VERSION
from products.warehouse_sources.backend.temporal.data_imports.sources.common.credentials_service import get_secret
from products.warehouse_sources.backend.temporal.data_imports.sources.common.grpc import make_tracked_channel
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http import (
    DEFAULT_RETRY,
    TrackedHTTPAdapter,
    make_tracked_session,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http.transport import BoundedRetry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import log_connection_open
from products.warehouse_sources.backend.temporal.data_imports.sources.common.primary_keys import resolve_merge_keys
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import (
    ColumnTypeCategory,
    ValidatedRowFilter,
    compute_projected_columns,
    is_multi_value_operator,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.identifiers import (
    BacktickIdentifierQuoter,
    BigQueryIdentifierQuoter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.implementation import (
    SQLSourceImplementation,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.incremental import (
    IncrementalFieldFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.bigquery import (
    BigQuerySourceConfig,
)
from products.warehouse_sources.backend.types import ExternalDataSchemaSyncType, IncrementalFieldType, PartitionSettings

__all__ = [
    "BIGQUERY_API_VERSION_V2",
    "BIGQUERY_DATASET_NOT_FOUND_ERROR",
    "BIGQUERY_INVALID_IDENTIFIER_ERROR",
    "BIGQUERY_PROJECT_NOT_FOUND_ERROR",
    "BIGQUERY_TOKEN_RESPONSE_ERROR",
    "BigQueryAuthInfo",
    "BigQueryCredentialsRejectedError",
    "BigQueryDatasetNotFoundError",
    "BigQueryImplementation",
    "BigQueryInvalidIdentifierError",
    "BigQueryTokenRefreshError",
    "bigquery_client",
    "bigquery_storage_read_client",
    "build_destination_table_prefix",
    "classify_bigquery_validation_error",
    "delete_all_temp_destination_tables",
    "delete_table",
    "filter_bigquery_incremental_fields",
    "resolve_bigquery_auth",
    "validate_bigquery_credentials",
]

# Host used both to build the Storage Read API gRPC channel and to label the
# tracked gRPC transport's logs/metrics.
BIGQUERY_STORAGE_HOST = "bigquerystorage.googleapis.com"

# `drive` is needed alongside `cloud-platform` because BigQuery external tables can be backed by
# Google Sheets or Drive files, and reading those goes out under the caller's Drive scope.
BIGQUERY_SCOPES = ["https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/cloud-platform"]

# Matches what batch exports mint for the same impersonation chain.
_IMPERSONATION_CREDENTIALS_LIFETIME_SECONDS = 3600

# The core BigQuery REST API is stable at v2 — every resource path is served under /bigquery/v2/ —
# so both the legacy unversioned pin and the explicit v2 label resolve to the same REST endpoint.
# `_REST_API_VERSION_BY_LABEL` is the single place to extend should BigQuery ever ship a new REST
# path version; mapping the legacy label onto v2 keeps existing pinned syncs byte-for-byte unchanged
# (the google-cloud-bigquery client has always talked to the v2 endpoint).
BIGQUERY_API_VERSION_V2 = "v2"
_REST_API_VERSION_BY_LABEL = {
    UNVERSIONED_API_VERSION: BIGQUERY_API_VERSION_V2,
    BIGQUERY_API_VERSION_V2: BIGQUERY_API_VERSION_V2,
}


def _bigquery_rest_api_version(api_version: str | None) -> str:
    """Map a source instance's opaque version pin onto BigQuery's REST API path segment."""
    return _REST_API_VERSION_BY_LABEL.get(api_version or "", BIGQUERY_API_VERSION_V2)


# Stable, source-specific marker for a failed service-account OAuth token refresh.
# Used both when raising below and when matching in `BigQuerySource.get_non_retryable_errors`,
# so it must stay free of volatile data (urls, ids, timestamps).
BIGQUERY_TOKEN_RESPONSE_ERROR = "BigQuery OAuth token endpoint returned an unexpected response"

# User-facing message for a missing dataset/table during schema discovery. Raised below and matched
# in `BigQuerySource.get_non_retryable_errors`, so it must stay free of volatile data (ids, regions).
BIGQUERY_DATASET_NOT_FOUND_ERROR = (
    "BigQuery couldn't find the configured dataset or table. It may have been deleted or renamed, or "
    "it may live in a different region — verify your dataset and table names, and set the dataset "
    "region in your source configuration if it isn't in the US."
)

# User-facing message for a missing or deleted GCP project, surfaced by google-api-core as "...
# Project <id> is not found. Make sure it references valid GCP project that hasn't been deleted.".
# Returned by `classify_bigquery_validation_error` below, and reused as the value
# `BigQuerySource.get_non_retryable_errors` maps the same vendor substring to on the sync path.
# Must stay free of volatile data (the project id), and must read correctly for both auth types
# (a key file's project_id, or a Google Cloud service account connection's project).
BIGQUERY_PROJECT_NOT_FOUND_ERROR = (
    "BigQuery couldn't find the Google Cloud project this source references. It may have been "
    "deleted, or the project ID from your service account key file or Google Cloud service "
    "account connection (or the configured dataset project) may be incorrect. Verify the "
    "project exists in Google Cloud and correct the project details in your source configuration."
)

# User-facing message for a syntactically invalid project/dataset ID (e.g. a value carrying
# parentheses or other characters BigQuery forbids). Raised below and matched in
# `BigQuerySource.get_non_retryable_errors`, so it must stay free of volatile data (the offending id).
# Kept generic across project vs dataset: the raw 400 can be either ("Invalid project ID" /
# "Invalid dataset ID"), and the two have different allowed character sets (dataset IDs allow
# underscores but not dashes; project IDs allow dashes but not underscores), so naming a specific
# allowlist or only one field would mislead half the cases.
BIGQUERY_INVALID_IDENTIFIER_ERROR = (
    "Your BigQuery Project ID or Dataset ID contains characters BigQuery doesn't allow. "
    "Please check the Project ID and Dataset ID in your source configuration."
)

BIGQUERY_UNSUPPORTED_CURSOR_ERROR = (
    "BigQuery can only sync incrementally on a date, timestamp or number column. Choose a different incremental field."
)

# Google's token endpoint rejected the service account grant (rotated/revoked private key or a
# deleted service account). Shared between onboarding credential validation and the sync-path
# classifier in `BigQuerySource.get_non_retryable_errors`, so the two stay in lockstep. The wording
# reads the same in both contexts ("upload a new key file"), so keep it free of context-specific
# phrasing like "re-enable the sync".
BIGQUERY_CREDENTIALS_REJECTED_ERROR = (
    "Your BigQuery service account credentials were rejected by Google. The key may have been "
    "rotated or revoked, or the service account deleted. Please reconnect the source with a working "
    "service account."
)

# The private key in the uploaded JSON key file couldn't be parsed (truncated/corrupted PEM body).
# Shared with the sync-path classifier for lockstep; wording is context-neutral.
BIGQUERY_INVALID_KEY_FILE_ERROR = (
    "We couldn't read the private key in your Google Cloud JSON key file — it appears truncated or "
    "corrupted. Please download a fresh service account key from Google Cloud and re-upload the JSON file."
)

# Matched in `BigQuerySource.get_non_retryable_errors`, so it must stay free of volatile data.
BIGQUERY_INVALID_TOKEN_URI_ERROR = GOOGLE_SERVICE_ACCOUNT_INVALID_TOKEN_URI_ERROR


class BigQueryInvalidTokenUriError(Exception):
    pass


def _require_google_token_uri(token_uri: str) -> str:
    try:
        return require_google_token_uri(token_uri)
    except InvalidGoogleTokenUriError:
        raise BigQueryInvalidTokenUriError(BIGQUERY_INVALID_TOKEN_URI_ERROR)


# Onboarding-time messages. Unlike the sync-path classifier these are only reached during credential
# validation, where the fix is to correct the input and try again rather than re-enable a sync.
BIGQUERY_MISSING_KEY_FILE_FIELDS_ERROR = (
    "Your Google Cloud JSON key file is missing required fields. Upload the full service account key "
    "downloaded from Google Cloud. It must include project_id, private_key, private_key_id, "
    "client_email, and token_uri."
)

BIGQUERY_VALIDATION_PERMISSION_DENIED_ERROR = (
    "BigQuery denied access to the configured dataset or tables. Make sure your service account has "
    "read access (for example the BigQuery Data Viewer role) on the dataset and the tables you want "
    "to sync, then try again."
)

BIGQUERY_VALIDATION_GENERIC_ERROR = (
    "Could not validate your BigQuery credentials. Please check your JSON key file, Project ID, "
    "Dataset ID, and dataset region, then try again."
)

BIGQUERY_NO_CREDENTIALS_ERROR = (
    "This BigQuery source has no credentials. Pick a Google Cloud service account, or upload a "
    "service account JSON key file."
)

BIGQUERY_INTEGRATION_NOT_FOUND_ERROR = (
    "The Google Cloud service account this source uses is no longer connected. Pick a service "
    "account again, then reconnect the source."
)

BIGQUERY_IMPERSONATION_UNAVAILABLE_ERROR = (
    "This PostHog instance cannot impersonate Google Cloud service accounts. Upload a service "
    "account JSON key file instead."
)

BIGQUERY_SERVICE_ACCOUNT_NOT_FOUND_ERROR = (
    "Google Cloud could not find the service account this source connects with. Check it still "
    "exists, then reconnect the source."
)

BIGQUERY_IMPERSONATION_PERMISSION_ERROR = (
    "PostHog cannot read your Google Cloud service account. Grant the PostHog service account the "
    "iam.serviceAccounts.get and Service Account Token Creator permissions on it, then reconnect "
    "the source."
)

# Raised when the PostHog worker cannot get PostHog's own Google Cloud credentials, the first hop of
# the impersonation chain. The customer's service account is never contacted, so no change on their
# side can fix it. Deliberately absent from `get_non_retryable_errors`, so the sync retries and the
# failure still reaches error tracking.
BIGQUERY_POSTHOG_CREDENTIALS_ERROR = (
    "PostHog could not get its own Google Cloud credentials, so it could not connect to your "
    "service account. This is a problem on PostHog's side, and you don't need to change your service "
    "account. Syncs retry automatically. If you are setting up the source, try again in a few minutes."
)

# Stable prefix of the ownership failure raised when the service account description does not name
# the connecting organization. The rest of the message carries the organization ID the user must add.
BIGQUERY_OWNERSHIP_UNVERIFIED_ERROR_PREFIX = "Could not verify that service account"

# Raised as a `Forbidden` (403) by every BigQuery REST/gRPC call when a VPC Service Controls
# perimeter in the customer's Google Cloud organization blocks the request outright, e.g. "VPC
# Service Controls: Request is prohibited by organization's policy. vpcServiceControlsUniqueIdentifier:
# ...". This is an org-level network policy the customer's Google Cloud admin controls, not an IAM
# role we can tell them to grant — retrying the same request only repeats the same denial. Shared
# between onboarding credential validation and the sync-path classifier in
# `BigQuerySource.get_non_retryable_errors`, so the two stay in lockstep.
BIGQUERY_VPC_SERVICE_CONTROLS_ERROR = (
    "A VPC Service Controls policy in your Google Cloud organization is blocking this request to "
    "BigQuery. Add an access level for PostHog to the perimeter around this project (or the "
    "dataset's project), or exempt BigQuery from the perimeter, then reconnect the source."
)


class BigQueryAuthResolutionError(Exception):
    """Carries a user-safe explanation of why a source's credentials could not be resolved."""


def is_bigquery_auth_error(error: BaseException) -> bool:
    """Whether `resolve_bigquery_auth` raised `error` with a message safe to show the user."""
    return isinstance(error, BigQueryAuthResolutionError | BigQueryInvalidTokenUriError)


# BigQuery occasionally fails a query job with a transient `jobInternalError`, surfaced from the
# `jobs.getQueryResults` REST call as a 400 BadRequest whose message ends "The job encountered an
# error during execution. Retrying the job may solve the problem.". The client's default job-retry
# predicate retries backendError / internalError / rateLimitExceeded but not this reason, so it
# escapes `QueryJob.result()` and crashes the import. BigQuery itself recommends retrying, so re-run
# the job in place — matched on its stable retry-recommendation wording, not the volatile job id/URL.
_BIGQUERY_JOB_RETRY_RECOMMENDED = "Retrying the job may solve the problem"

# BigQuery has a second wording for the same transient `jobInternalError` condition above, seen from
# the same `jobs.getQueryResults` call: "The job encountered an internal error during execution and
# was unable to complete successfully." — no "Retrying the job may solve the problem" suffix, so
# `_BIGQUERY_JOB_RETRY_RECOMMENDED` doesn't catch it and it escapes `QueryJob.result()` the same way.
# Matched on its own stable wording, not the volatile job id/URL.
_BIGQUERY_JOB_INTERNAL_ERROR = "encountered an internal error during execution and was unable to complete successfully"


def _is_transient_rate_quota_exceeded(exc: Exception) -> bool:
    """True for BigQuery's per-second rate quotas, which are transient and recover on their own.

    BigQuery caps some operations by a per-second rate (e.g. "Quota exceeded: Your project ...
    exceeded quota for tabledata.list bytes per second per project."), surfaced from
    `jobs.getQueryResults` as a `Forbidden` (403, reason `quotaExceeded`). The quota window resets
    each second, so a query that trips one recovers within moments — but the library's own retry
    predicates only cover `rateLimitExceeded` / `backendError` / `internalError`, not
    `quotaExceeded`, so neither the API-call retry nor the job retry waits it out and the read/copy
    query crashes the whole sync. This is distinct from the administrator-set "Custom quota
    exceeded" daily cost cap (kept non-retryable in `get_non_retryable_errors`), which resets only
    on Google's daily schedule and must not be retried in place. Matched on the stable "per second"
    wording rather than the volatile project/quota id.
    """
    message = str(exc)
    return "per second" in message and "Custom quota exceeded" not in message


def _is_transient_queued_jobs_quota_exceeded(exc: Exception) -> bool:
    """True for BigQuery's "maximum number of queued jobs" quota, which is transient.

    When a project already has the maximum number of query jobs queued, BigQuery rejects a fresh
    `jobs.insert` with a `Forbidden` (403, reason `quotaExceeded`, location `max_queued_jobs`) whose
    message reads "Quota exceeded: ... exceeded quota for max number of jobs that can be queued per
    project.". The queue drains as running jobs finish, so resubmitting a moment later succeeds — but
    the library's own retry predicates only cover `rateLimitExceeded` / `backendError` /
    `internalError`, not `quotaExceeded`, so the insert isn't retried and the whole sync crashes.
    Unlike the per-second rate quota this is rejected at job creation rather than
    `jobs.getQueryResults`, so the `retry` on `client.query()` — not just its `job_retry` — has to
    cover it. Distinct from the administrator-set "Custom quota exceeded" daily cost cap (kept
    non-retryable in `get_non_retryable_errors`). Matched on the stable queue-quota wording rather
    than the volatile project/job id.
    """
    return "max number of jobs that can be queued" in str(exc)


def _query_should_retry(exc: Exception) -> bool:
    # Defer to the library's own default predicate for the reasons it already covers; importing it
    # directly (rather than reading the private `Retry._predicate`) means a library rename fails
    # loudly at import instead of silently dropping that default coverage.
    message = str(exc)
    return (
        _BIGQUERY_JOB_RETRY_RECOMMENDED in message
        or _BIGQUERY_JOB_INTERNAL_ERROR in message
        or _is_transient_rate_quota_exceeded(exc)
        or _is_transient_queued_jobs_quota_exceeded(exc)
        or _job_should_retry(exc)
    )


# Limits on the waits of one import. The BigQuery client passes `timeout=None` to its HTTP session
# by default, and a streaming read has no limit between two pages, so without these a connection
# that goes silent holds its worker until the activity ends.
#
# Each REST request, as (connect, read) seconds. The read limit is on one silent socket read, and
# the server answers a wait for a query job every few seconds, so a job that runs for a long time
# never reaches it.
BIGQUERY_HTTP_TIMEOUT_SECONDS: tuple[float, float] = (10.0, 120.0)
# The exact count of a filtered read. Its result feeds the progress display and the billing limit
# check only, so a count that is not done by this time gives 0 (unknown).
BIGQUERY_ROW_COUNT_JOB_TIMEOUT_SECONDS = 120
# The query job that copies the rows to a temporary table before the first row is read. It sorts
# the full result of an incremental read, so it gets a long limit.
BIGQUERY_COPY_JOB_TIMEOUT_SECONDS = 2 * 60 * 60
# The wait for one page of the Storage Read API stream. A read that keeps returning pages starts
# a new wait with each page.
BIGQUERY_READ_ROWS_IDLE_TIMEOUT_SECONDS = 10 * 60

# HTTP/2 keepalive pings let gRPC find a connection that a proxy or NAT dropped without a reset.
_BIGQUERY_STORAGE_KEEPALIVE_OPTIONS: tuple[tuple[str, int], ...] = (
    ("grpc.keepalive_time_ms", 60 * 1000),
    ("grpc.keepalive_timeout_ms", 20 * 1000),
    ("grpc.keepalive_permit_without_calls", 0),
)

# Stable prefixes, matched by `BigQuerySource.get_retryable_errors`.
BIGQUERY_JOB_TIMEOUT_ERROR = "BigQuery did not finish the query job"
BIGQUERY_READ_TIMEOUT_ERROR = "BigQuery sent no rows"


class BigQueryJobTimeoutError(Exception):
    """A query job was not done at its limit. A later attempt can succeed."""

    def __init__(self, timeout_seconds: float) -> None:
        super().__init__(f"{BIGQUERY_JOB_TIMEOUT_ERROR} within {timeout_seconds:g} seconds, so PostHog ended it")


class BigQueryReadTimeoutError(Exception):
    """The Storage Read API stream sent no page before the limit. A later attempt can succeed."""

    def __init__(self, timeout_seconds: float) -> None:
        super().__init__(f"{BIGQUERY_READ_TIMEOUT_ERROR} for {timeout_seconds:g} seconds, so PostHog ended the read")


class _DeadlineAuthorizedSession(AuthorizedSession):
    """An authorized session whose requests always have a timeout.

    A default on the session is not sufficient, because the BigQuery client passes an explicit
    `timeout=None` for each call that the caller gave no timeout.
    """

    def request(  # type: ignore[override]
        self,
        method: str,
        url: str,
        data: Any = None,
        headers: Any = None,
        max_allowed_time: float | None = None,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        return super().request(
            method,
            url,
            data=data,
            headers=headers,
            max_allowed_time=max_allowed_time,
            timeout=BIGQUERY_HTTP_TIMEOUT_SECONDS if timeout is None else timeout,
            **kwargs,
        )


def _wait_for_job(job: Any, *, timeout_seconds: float, **result_kwargs: Any) -> Any:
    """Wait for a query job, and raise `BigQueryJobTimeoutError` when it is not done in time."""
    try:
        return job.result(timeout=timeout_seconds, **result_kwargs)
    except concurrent.futures.TimeoutError as e:
        try:
            # The job would run on, and bill the customer, with nothing to read its result.
            job.cancel(timeout=BIGQUERY_HTTP_TIMEOUT_SECONDS[1])
        except Exception as cancel_error:
            structlog.get_logger().debug("Could not cancel a BigQuery job at its limit", error=str(cancel_error))
        raise BigQueryJobTimeoutError(timeout_seconds) from e


def _pages_with_idle_timeout(
    pages: Iterator[_T], *, timeout_seconds: float, end_read: Callable[[], None]
) -> Iterator[_T]:
    """Yield `pages`, and raise `BigQueryReadTimeoutError` when one does not come in time.

    A gRPC deadline covers the stream as a whole, so it cannot tell a silent stream from a long
    one. At the limit a timer thread calls `end_read`, which must make the blocked read raise.
    """
    while True:
        expired = threading.Event()

        def _expire(expired: threading.Event = expired) -> None:
            expired.set()
            end_read()

        timer = threading.Timer(timeout_seconds, _expire)
        timer.daemon = True
        timer.start()
        try:
            page = next(pages)
        except StopIteration:
            return
        except Exception as e:
            if expired.is_set():
                raise BigQueryReadTimeoutError(timeout_seconds) from e
            raise
        finally:
            timer.cancel()
        yield page


# `job_retry` recovers a failed query *job* (a retryable reason surfaced from `jobs.getQueryResults`);
# `retry` recovers the job-*creation* API call (`jobs.insert`). BigQuery's transient queued-jobs quota
# is rejected at insert, which `job_retry` never wraps, so the create path needs its own retry.
BIGQUERY_QUERY_JOB_RETRY = DEFAULT_JOB_RETRY.with_predicate(_query_should_retry)
BIGQUERY_QUERY_CREATE_RETRY = bigquery.DEFAULT_RETRY.with_predicate(_query_should_retry)


# The Storage Read API can drop a ReadRows stream mid-flight with a transient gRPC INTERNAL error
# ("Received RST_STREAM with error code 2"). The client's default ReadRows retry only reconnects on
# ServiceUnavailable, so the INTERNAL escapes as an unhandled InternalServerError and fails the whole
# read, and with it the import activity, which then re-runs the (potentially large) temp-table copy
# from scratch. Reconnecting resumes the stream from the last-read offset, so widen the default
# predicate to also retry INTERNAL. Parameters mirror the library's default ReadRows retry.
BIGQUERY_READ_ROWS_RETRY = Retry(
    predicate=if_exception_type(ServiceUnavailable, InternalServerError),
    initial=0.1,
    maximum=60.0,
    multiplier=1.3,
    deadline=86400.0,
)


# The same transient gRPC INTERNAL error can surface one call earlier, from `create_read_session`
# itself, before any stream exists to reconnect. The client's default create_read_session retry
# only covers DeadlineExceeded/ServiceUnavailable, so INTERNAL escapes as an unhandled
# InternalServerError and fails the whole import activity. No stream has been read yet at this
# point, so retrying just creates a fresh session. Parameters mirror the library's default
# create_read_session retry, widened to also retry INTERNAL.
BIGQUERY_CREATE_READ_SESSION_RETRY = Retry(
    predicate=if_exception_type(DeadlineExceeded, ServiceUnavailable, InternalServerError),
    initial=0.1,
    maximum=60.0,
    multiplier=1.3,
    deadline=600.0,
)


# `AuthorizedSession` builds its own internal session for refreshing the service-account OAuth
# access token, and its default adapter only retries connection errors, not HTTP error responses.
# Google's OAuth token endpoint can fail the refresh POST with a transient 502/503/504 (a Google-side
# infrastructure blip on accounts.google.com / oauth2.googleapis.com — the same condition already
# tolerated as a non-fatal cleanup hiccup in `build_pipeline`'s `finally` block), which otherwise
# escapes every call site as an opaque `RefreshError` and crashes the whole import activity. POST is
# normally excluded from urllib3's retryable methods since it's often non-idempotent, but a failed
# token request mints no token, so retrying it here duplicates no side effect.
BIGQUERY_TOKEN_REFRESH_RETRY = BoundedRetry(
    total=3,
    backoff_factor=0.5,
    status_forcelist=(502, 503, 504),
    allowed_methods=frozenset(["POST"]),
    raise_on_status=False,
)


class BigQueryDatasetNotFoundError(Exception):
    """Raised when schema discovery queries a dataset/table that doesn't exist in the queried region.

    `client.query()` raises a `google.api_core.exceptions.NotFound` whose `str()` is a raw
    "404 Not found: Dataset ... was not found in location US ... Job ID: ..." — BigQuery job
    internals the user can't act on, which would otherwise leak straight to the create/validate
    response. We re-raise it with the same actionable wording we map this condition to during syncs.
    """


class BigQueryInvalidIdentifierError(Exception):
    """Raised when schema discovery is given a syntactically invalid project/dataset ID.

    `client.query()` raises a `google.api_core.exceptions.BadRequest` whose `str()` is a raw
    `400 Invalid dataset ID "..."` / `Invalid project ID "..."` carrying the offending value plus
    job internals (location, job id) — none of which the user can act on. A value like `(default)`
    fails because parentheses aren't allowed. We re-raise it with actionable wording instead of
    leaking the raw 400 to the create/validate response. Deterministic config error — non-retryable.
    """


class BigQueryTokenRefreshError(Exception):
    """Raised when the service-account OAuth token endpoint returns a non-JSON-object 200.

    google-auth's `jwt_grant` reads `response_data["access_token"]` while guarding only
    against `KeyError`. When the token endpoint replies 200 with a body that isn't a JSON
    object — an intercepting proxy, or a misconfigured `token_uri` in the service-account
    key file — `response_data` is a `str` and the lookup raises an opaque
    `TypeError: string indices must be integers` instead of a `RefreshError`. We re-raise it
    as this clear, non-retryable error so the sync stops hammering an endpoint that can't
    authenticate us, and the user gets an actionable message.
    """


class BigQueryCredentialsRejectedError(Exception):
    """Raised when Google rejects the service-account grant with `invalid_grant`.

    google-auth raises a `RefreshError` whose `str()` is an opaque tuple repr
    (`('invalid_grant: Invalid JWT Signature.', {...})`). A rotated/revoked key or deleted
    service account can't be recovered by retrying, so we re-raise it as this clear message
    rather than leaking the repr to the source-creation wizard. The message keeps the
    `invalid_grant` marker so `get_non_retryable_errors` still matches it on the sync path.
    """


def build_destination_table_prefix(schema_id: str | None) -> str:
    return f"__posthog_import_{schema_id.replace('-', '_') if schema_id else ''}"


def _normalize_identifier(value: str) -> str:
    """Trim whitespace from a user-supplied BigQuery identifier.

    Project and dataset IDs are pasted into the source form by hand, so a stray
    leading or trailing space slips in easily. BigQuery then rejects every
    request with an opaque `BadRequest: Invalid project ID ' ...'` /
    `Invalid dataset ID ' ...'` that no amount of retrying can fix. Trimming
    here keeps the sync working instead of failing on a copy-paste artifact.
    """
    return value.strip()


def _resolve_project_id(config: BigQuerySourceConfig) -> str:
    key_file = config.auth_type.key_file
    if key_file is None:
        raise BigQueryAuthResolutionError(BIGQUERY_NO_CREDENTIALS_ERROR)
    return _normalize_identifier(key_file.project_id)


def _resolve_dataset_id(config: BigQuerySourceConfig) -> str:
    return _normalize_identifier(config.dataset_id)


def _resolve_region(config: BigQuerySourceConfig) -> str | None:
    if (
        config.use_custom_region
        and config.use_custom_region.enabled
        and config.use_custom_region.region is not None
        and _normalize_identifier(config.use_custom_region.region) != ""
    ):
        return _normalize_identifier(config.use_custom_region.region)
    return None


def _resolve_dataset_project_id(config: BigQuerySourceConfig) -> str | None:
    if (
        config.dataset_project
        and config.dataset_project.enabled
        and config.dataset_project.dataset_project_id is not None
        and _normalize_identifier(config.dataset_project.dataset_project_id) != ""
    ):
        return _normalize_identifier(config.dataset_project.dataset_project_id)
    return None


@frozen
class BigQueryAuthInfo:
    """The identity a sync runs as: the project it bills to, and the credentials it signs with.

    Resolved once per run from whichever authentication the source is configured with, so every
    client the sync opens shares one credential object (and therefore one refreshed token).
    """

    project_id: str
    credentials: google_auth_credentials.Credentials


def _service_account_key_credentials(
    project_id: str,
    private_key: str,
    private_key_id: str,
    client_email: str,
    token_uri: str,
) -> google_auth_credentials.Credentials:
    return service_account.Credentials.from_service_account_info(
        {
            "private_key": private_key,
            "private_key_id": private_key_id,
            "token_uri": _require_google_token_uri(token_uri),
            "client_email": client_email,
            "project_id": _normalize_identifier(project_id),
        },
        scopes=BIGQUERY_SCOPES,
    )


def _impersonated_credentials(service_account_email: str, team_id: int) -> google_auth_credentials.Credentials:
    """Credentials for a service account PostHog impersonates rather than holds a key for.

    Chains off the same PostHog identity BigQuery batch exports impersonate with, so a customer
    grants one PostHog principal the token-creator role and both imports and exports work.
    """
    # Imported here so the source registry — which the API imports on every request path — does not
    # pull in the batch-export Temporal module.
    from products.batch_exports.backend.facade.destinations.bigquery import (  # noqa: PLC0415 — keeps the batch-export Temporal module off the source registry's import path
        GoogleCloudCredentialsError,
        MissingRequiredPermissionsError,
        ServiceAccountNotFoundError,
        ServiceAccountOwnershipError,
        ensure_our_google_cloud_credentials_are_valid,
        get_our_google_cloud_credentials,
        verify_impersonated_service_account_ownership,
    )

    if not settings.BATCH_EXPORT_BIGQUERY_STS_AUDIENCE_FIELD or not get_secret("BATCH_EXPORT_BIGQUERY_SERVICE_ACCOUNT"):
        raise BigQueryAuthResolutionError(BIGQUERY_IMPERSONATION_UNAVAILABLE_ERROR)

    # The ownership check below authenticates with PostHog's own credentials. If this worker cannot
    # get them, the check fails with the same "getAccessToken denied" text that a missing grant on
    # the customer's service account produces, and the sync tells the customer to fix IAM they
    # already set up. Batch exports run the same check first for the same reason.
    try:
        async_to_sync(ensure_our_google_cloud_credentials_are_valid)()
    except GoogleCloudCredentialsError as e:
        raise BigQueryAuthResolutionError(BIGQUERY_POSTHOG_CREDENTIALS_ERROR) from e

    # Confirm the team owns the account before impersonating it, or a team that merely knows another
    # org's service account email could have PostHog read that org's data on its behalf. Batch
    # exports and the BigQuery destination writer guard the same way at the same point.
    try:
        async_to_sync(verify_impersonated_service_account_ownership)(service_account_email, team_id)
    except ServiceAccountNotFoundError as e:
        raise BigQueryAuthResolutionError(BIGQUERY_SERVICE_ACCOUNT_NOT_FOUND_ERROR) from e
    except MissingRequiredPermissionsError as e:
        raise BigQueryAuthResolutionError(BIGQUERY_IMPERSONATION_PERMISSION_ERROR) from e
    except ServiceAccountOwnershipError as e:
        # Already phrased for the customer, and it names the organization ID they must add.
        raise BigQueryAuthResolutionError(str(e)) from e

    return google_auth_impersonated_credentials.Credentials(
        source_credentials=get_our_google_cloud_credentials(),
        target_principal=service_account_email,
        target_scopes=BIGQUERY_SCOPES,
        lifetime=_IMPERSONATION_CREDENTIALS_LIFETIME_SECONDS,
    )


def _resolve_auth_from_integration(integration_id: int, team_id: int) -> BigQueryAuthInfo:
    try:
        integration = IntegrationManager.google_cloud_service_account.credentials.get(team_id, integration_id)
    except IntegrationNotFound:
        raise BigQueryAuthResolutionError(BIGQUERY_INTEGRATION_NOT_FOUND_ERROR) from None

    google_cloud_integration = GoogleCloudServiceAccountIntegration(integration)
    if google_cloud_integration.has_key():
        info = google_cloud_integration.service_account_info
        credentials = _service_account_key_credentials(
            project_id=info["project_id"],
            private_key=info["private_key"],
            private_key_id=info["private_key_id"],
            client_email=info["client_email"],
            token_uri=info["token_uri"],
        )
    else:
        credentials = _impersonated_credentials(google_cloud_integration.service_account_email, team_id)

    return BigQueryAuthInfo(
        project_id=_normalize_identifier(google_cloud_integration.project_id), credentials=credentials
    )


def _resolve_auth_from_key_file(config: BigQuerySourceConfig) -> BigQueryAuthInfo:
    key_file = config.auth_type.key_file
    if key_file is None:
        raise BigQueryAuthResolutionError(BIGQUERY_NO_CREDENTIALS_ERROR)
    if not all(
        (key_file.project_id, key_file.private_key, key_file.private_key_id, key_file.client_email, key_file.token_uri)
    ):
        raise BigQueryAuthResolutionError(BIGQUERY_MISSING_KEY_FILE_FIELDS_ERROR)

    return BigQueryAuthInfo(
        project_id=_resolve_project_id(config),
        credentials=_service_account_key_credentials(
            project_id=key_file.project_id,
            private_key=key_file.private_key,
            private_key_id=key_file.private_key_id,
            client_email=key_file.client_email,
            token_uri=key_file.token_uri,
        ),
    )


def resolve_bigquery_auth(config: BigQuerySourceConfig, team_id: int | None) -> BigQueryAuthInfo:
    """Resolve the credentials a source runs with, from the authentication type it was set up with.

    The selection decides the credential on its own: a source that carries both a stored key file
    and an integration id (one edited from one type to the other) runs on the selected one, so the
    other stops being an active credential the moment the user switches away from it.
    """
    if config.auth_type.selection != "service_account":
        return _resolve_auth_from_key_file(config)

    integration_id = config.auth_type.google_cloud_service_account_integration_id
    if integration_id is None:
        raise BigQueryAuthResolutionError(BIGQUERY_NO_CREDENTIALS_ERROR)
    if team_id is None:
        raise BigQueryAuthResolutionError(BIGQUERY_NO_CREDENTIALS_ERROR)
    return _resolve_auth_from_integration(int(integration_id), team_id)


def _resolve_query_project(config: BigQuerySourceConfig, fallback_project_id: str) -> str:
    """Project used to run INFORMATION_SCHEMA discovery queries.

    Prefers the (optional) dataset project over the project the credentials authenticate as,
    mirroring the routing the rest of the source uses.
    """
    dataset_project_id = _resolve_dataset_project_id(config)
    return dataset_project_id if dataset_project_id is not None else fallback_project_id


@contextlib.contextmanager
def bigquery_client(
    project_id: str,
    location: str | None,
    credentials: google_auth_credentials.Credentials,
    api_version: str = BIGQUERY_API_VERSION_V2,
) -> typing.Iterator[bigquery.Client]:
    """Manage a BigQuery client."""
    project_id = _normalize_identifier(project_id)
    # See `BIGQUERY_TOKEN_REFRESH_RETRY`: hand `AuthorizedSession` our own retrying session for
    # credential refresh, instead of the default one whose adapter never retries a 502/503/504.
    # `capture=False` keeps the OAuth response (it carries the minted bearer token) out of HTTP
    # sample capture.
    auth_request_session = make_tracked_session(retry=BIGQUERY_TOKEN_REFRESH_RETRY, capture=False)
    # AuthorizedSession is a `requests.Session` subclass that injects the OAuth2
    # bearer token. Mount our TrackedHTTPAdapter on it so every BigQuery REST
    # call is logged and metered alongside the other warehouse sources.
    authed_session = _DeadlineAuthorizedSession(credentials, auth_request=GoogleAuthRequest(auth_request_session))
    tracked_adapter = TrackedHTTPAdapter(max_retries=DEFAULT_RETRY)
    authed_session.mount("https://", tracked_adapter)
    authed_session.mount("http://", tracked_adapter)
    client = bigquery.Client(
        project=project_id,
        location=location,
        credentials=credentials,
        _http=authed_session,
    )
    # Pin the REST API version segment the client builds request paths from (/bigquery/<version>/).
    # BigQuery is stable at v2, so this matches the library default — setting it makes the source's
    # version pin authoritative rather than implicit. Written fail-soft on the private `_connection`
    # like the API_BASE_URL read below, so a library rename degrades instead of crashing the sync.
    connection = getattr(client, "_connection", None)
    if connection is not None:
        connection.API_VERSION = api_version
    # `_connection.API_BASE_URL` is the endpoint the client will actually call (it honors
    # api_endpoint overrides and universe-domain hosts), so the logged host can't drift.
    # It's a private attribute, so read it fail-soft: a library rename must degrade the log
    # field, not crash the sync.
    api_base_url: str = getattr(getattr(client, "_connection", None), "API_BASE_URL", None) or "bigquery.googleapis.com"
    log_connection_open(
        db_host=urlparse(api_base_url).hostname or api_base_url,
        via="vendor_https",
        project_id=project_id,
    )

    try:
        yield client
    finally:
        client.close()


@contextlib.contextmanager
def bigquery_storage_read_client(credentials: google_auth_credentials.Credentials):
    """Manage a BigQuery Storage client."""
    # Build the credential-bearing gRPC channel ourselves, wrap it in the tracked
    # interceptors, then hand it to the transport. Passing a `channel` makes the
    # transport ignore credentials, so they must already be baked into the channel
    # via `create_channel(credentials=...)`. This routes the Storage Read API's
    # create_read_session (unary) + read_rows (server-streaming) RPCs through our
    # logging / metrics / sample-capture pipeline.
    #
    # `read_rows` streams Arrow record batches whose ReadRowsResponse messages
    # routinely exceed gRPC's default 4 MiB client receive limit (wide rows or large
    # string columns such as GeoJSON push a single message past it). When the
    # transport builds its own channel it sets both message-length limits to -1
    # (unlimited); because we supply the channel ourselves that default is skipped,
    # so we must replicate it here. Without it large pages fail with RESOURCE_EXHAUSTED
    # "Received message larger than max" and the sync can never make progress.
    channel = BigQueryReadGrpcTransport.create_channel(
        host=BIGQUERY_STORAGE_HOST,
        credentials=credentials,
        options=[
            ("grpc.max_send_message_length", -1),
            ("grpc.max_receive_message_length", -1),
            *_BIGQUERY_STORAGE_KEEPALIVE_OPTIONS,
        ],
    )
    tracked_channel = make_tracked_channel(channel, host=BIGQUERY_STORAGE_HOST)
    transport = BigQueryReadGrpcTransport(channel=tracked_channel)

    try:
        client = bigquery_storage.BigQueryReadClient(transport=transport)
        yield client
    finally:
        # We own the channel (built above), so we must close it — otherwise each
        # sync leaks an open gRPC channel + its file descriptors. Closing the
        # transport closes the underlying channel.
        transport.close()


def _detect_dataset_region(config: BigQuerySourceConfig, auth: BigQueryAuthInfo) -> str | None:
    """Resolve the dataset's BigQuery location for schema-discovery queries.

    Credentials validate with a region-agnostic table listing, but a query job created
    without an explicit location defaults to the US multi-region — so a dataset that lives
    in another region passes validation yet fails discovery with "... was not found in
    location US". `get_dataset` is region-agnostic, so read the dataset's real location and
    pin discovery to it. Returns None on any failure, leaving the original behaviour intact.
    """
    with bigquery_client(auth.project_id, None, auth.credentials) as bq:
        try:
            dataset_ref = bq.dataset(
                _resolve_dataset_id(config), project=_resolve_query_project(config, auth.project_id)
            )
            return bq.get_dataset(dataset_ref).location
        except Exception as e:
            # Best-effort: fall back to the default location so `get_columns` still surfaces the
            # actionable not-found error. Log rather than capture, to keep the fallback visible
            # without spamming error tracking.
            structlog.get_logger().warning("Failed to auto-detect BigQuery dataset region", exc_info=e)
            return None


def delete_table(
    table_id: str,
    project_id: str,
    location: str | None,
    credentials: google_auth_credentials.Credentials,
) -> None:
    with bigquery_client(project_id, location, credentials) as bq:
        bq.delete_table(table_id, not_found_ok=True)


def delete_all_temp_destination_tables(
    dataset_id: str,
    table_prefix: str,
    project_id: str,
    location: str | None,
    dataset_project_id: str | None,
    credentials: google_auth_credentials.Credentials,
    logger: None | FilteringBoundLogger,
) -> None:
    with bigquery_client(project_id, location, credentials) as bq:
        try:
            tables = bq.list_tables(bq.dataset(dataset_id, project=dataset_project_id or project_id))
            for table in tables:
                if table.table_id.startswith(table_prefix):
                    bq.delete_table(table.reference)
                    if logger:
                        logger.debug(f"Deleted bigquery table {table.table_id}")
        except (Forbidden, NotFound, RefreshError) as e:
            # Best-effort cleanup. If the service account has lost permission to list/delete
            # tables, the dataset no longer exists, or a token refresh fails for any reason
            # (rejected credentials from a rotated/revoked key — `RefreshError: invalid_grant` — or
            # a transient refresh error), there's nothing to recover here. Rejected credentials, the
            # common case, are already surfaced with an actionable message on the main sync path via
            # `get_non_retryable_errors`; a transient refresh failure just leaves temp tables to be
            # cleaned up on the next run. Log quietly rather than capturing an expected,
            # non-actionable condition that would otherwise fire on every sync for an affected source.
            if logger:
                logger.warning(f"Skipping temp table cleanup for dataset {dataset_id}: {e}")
        except BadRequest as e:
            if "Invalid resource name" in str(e):
                # A dataset/project ID containing characters BigQuery's resource-name validation
                # rejects (e.g. a Dataset ID field mistakenly set to "project.dataset") makes
                # `bq.dataset(...)` build an invalid path for this REST call, distinct from the
                # "Invalid project ID"/"Invalid dataset ID" wording query jobs raise for the same
                # misconfiguration (see `BigQuerySource.get_non_retryable_errors`). It's
                # deterministic and already surfaces non-retryably elsewhere in the sync, so log
                # quietly here too rather than capturing noise on every run for an affected source.
                if logger:
                    logger.warning(f"Skipping temp table cleanup for dataset {dataset_id}: {e}")
            else:
                capture_exception(e)
        except Exception as e:
            capture_exception(e)


def filter_bigquery_incremental_fields(
    columns: list[tuple[str, str, bool]],
) -> list[tuple[str, IncrementalFieldType, bool]]:
    results: list[tuple[str, IncrementalFieldType, bool]] = []
    for column_name, type, nullable in columns:
        type = type.upper()
        if type.startswith("TIMESTAMP"):
            results.append((column_name, IncrementalFieldType.Timestamp, nullable))
        elif type.startswith("DATETIME"):
            results.append((column_name, IncrementalFieldType.DateTime, nullable))
        elif type.startswith("DATE"):
            results.append((column_name, IncrementalFieldType.Date, nullable))
        elif (
            type.startswith("INT64")
            or type.startswith("NUMERIC")
            or type.startswith("BIGNUMERIC")
            or type.startswith("INT")
            or type.startswith("SMALLINT")
            or type.startswith("INTEGER")
            or type.startswith("BIGINT")
            or type.startswith("TINYINT")
            or type.startswith("BYTEINT")
        ):
            results.append((column_name, IncrementalFieldType.Integer, nullable))

    return results


def classify_bigquery_validation_error(e: Exception) -> str:
    """Map a failure raised while validating a source to the message the wizard shows.

    Mirrors the stable substrings the sync-path classifier keys off, so the wizard names the same
    root causes. Ordering matches `get_non_retryable_errors`: identifier/dataset before the generic
    access-denied so the more specific message wins.
    """
    if isinstance(e, BigQueryAuthResolutionError | BigQueryInvalidTokenUriError):
        # Raised by us, already phrased for the customer.
        return str(e)

    message = str(e)
    if "Unable to load PEM file" in message:
        return BIGQUERY_INVALID_KEY_FILE_ERROR
    if "invalid_grant" in message:
        return BIGQUERY_CREDENTIALS_REJECTED_ERROR
    if "iam.serviceAccounts.getAccessToken" in message and "denied" in message:
        # Raised as a `RefreshError` when Google rejects the impersonated-credentials token
        # refresh: the ownership check only needs `iam.serviceAccounts.get`, so this can fail
        # even though that check passed. Same remediation (grant Token Creator) as
        # `BIGQUERY_IMPERSONATION_PERMISSION_ERROR`, so reuse its wording. Doesn't match the
        # generic "Access Denied"/"PermissionDenied"/"permission denied" wording below (this
        # message reads "Permission '...' denied on resource"), so it would otherwise fall
        # through to the generic message and get captured as unexpected noise. Requiring
        # "denied" alongside the permission name keeps this from matching an opaque
        # `RefreshError` that merely mentions the permission without actually denying it.
        return BIGQUERY_IMPERSONATION_PERMISSION_ERROR
    if (
        "Invalid project ID" in message
        or "Invalid dataset ID" in message
        or "ProjectId must be non-empty" in message
        or "Invalid resource name" in message
    ):
        return BIGQUERY_INVALID_IDENTIFIER_ERROR
    if "was not found in location" in message or "Not found: Dataset" in message:
        return BIGQUERY_DATASET_NOT_FOUND_ERROR
    if "Make sure it references valid GCP project" in message:
        # `list_tables` (the connection check below) raises this `NotFound` when the project
        # itself does not exist or was deleted, not only the dataset, e.g. "... Project <id>
        # is not found. Make sure it references valid GCP project that hasn't been deleted.".
        # Distinct from the dataset-not-found case above, which names an existing project.
        return BIGQUERY_PROJECT_NOT_FOUND_ERROR
    if "VPC Service Controls" in message:
        return BIGQUERY_VPC_SERVICE_CONTROLS_ERROR
    if "Access Denied" in message or "PermissionDenied" in message or "permission denied" in message:
        return BIGQUERY_VALIDATION_PERMISSION_DENIED_ERROR
    # Genuinely unexpected — keep the signal, and fall back to a generic message so no raw
    # exception text (which can embed ids or tokens) reaches the user.
    capture_exception(e)
    return BIGQUERY_VALIDATION_GENERIC_ERROR


def validate_bigquery_credentials(
    dataset_id: str,
    project_id: str,
    credentials: google_auth_credentials.Credentials,
    dataset_project_id: str | None,
    location: str | None,
) -> tuple[bool, str | None]:
    """Validate BigQuery credentials at onboarding time.

    Returns ``(True, None)`` when the service account can list the configured dataset, or
    ``(False, message)`` with an actionable reason. The common failure modes here (bad/rejected
    key, missing dataset, wrong region, missing IAM read access) are expected user/config errors,
    so they're mapped to a clear message instead of surfacing a bare "invalid credentials" and are
    not reported to error tracking — only genuinely unexpected failures are captured.
    """
    # Trim copy-paste whitespace from the identifiers before they reach BigQuery,
    # which otherwise rejects them with an opaque `Invalid project ID`/`Invalid dataset ID`.
    project_id = _normalize_identifier(project_id)
    dataset_id = _normalize_identifier(dataset_id)
    dataset_project_id = _normalize_identifier(dataset_project_id) if dataset_project_id else dataset_project_id
    location = _normalize_identifier(location) if location else location

    try:
        with bigquery_client(project_id, location, credentials) as bq:
            tables = bq.list_tables(
                bq.dataset(dataset_id, project=dataset_project_id or project_id),
                retry=bigquery.DEFAULT_RETRY.with_timeout(5),
            )
            # `list_tables` returns a lazy iterator; the REST request runs only when a page is
            # consumed. Pull the first page inside the client context so identifier, dataset,
            # permission, and auth errors surface here instead of validating an unmade request.
            next(tables.pages, None)
        return True, None
    except Exception as e:
        return False, classify_bigquery_validation_error(e)


def _get_partition_settings(
    table: bigquery.Table,
    client: bigquery.Client,
    partition_size_bytes: int = DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES,
) -> PartitionSettings | None:
    """Get partition settings for given BigQuery table.

    The `bigquery.Table` is refreshed to obtain latest number of rows and number
    of bytes. This will fail if the table doesn't exist.
    """
    table = client.get_table(table)

    if not table.num_rows or not table.num_bytes:
        return None

    avg_row_size = table.num_bytes / table.num_rows

    # Partition must have at least one row
    partition_size = max(round(partition_size_bytes / avg_row_size), 1)
    partition_count = math.floor(table.num_rows / partition_size)

    if partition_count == 0:
        return PartitionSettings(partition_count=1, partition_size=partition_size)

    return PartitionSettings(partition_count=partition_count, partition_size=partition_size)


def _get_primary_keys_for_table(table: bigquery.Table, client: bigquery.Client) -> list[str] | None:
    """Attempt to fetch primary keys for a BigQuery table.

    We will also attempt to look at table constraints to find primary keys.
    Otherwise, try to default to "id".
    """
    existing_fields = {field.name for field in table.schema}

    query = f"""
    SELECT kcu.column_name
    FROM `{table.dataset_id}`.INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
    JOIN `{table.dataset_id}`.INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
    ON tc.constraint_name = kcu.constraint_name
    WHERE tc.table_name = '{table.table_id}'
    AND tc.constraint_type = 'PRIMARY KEY'
    """

    job_config = QueryJobConfig()
    rows = _query_result_with_job_retry(client, query, job_config=job_config, project=table.project)

    primary_keys = []
    for row in rows:
        field_name = row["column_name"].removeprefix(f"{table.table_id}.")

        if field_name not in existing_fields:
            return None

        primary_keys.append(field_name)

    if not primary_keys:
        if "id" in existing_fields:
            return ["id"]
        return None
    return primary_keys


def _get_merge_keys(
    stored_keys: list[str] | None,
    detected_keys: list[str] | None,
    table: bigquery.Table,
    enabled_columns: list[str] | None,
    incremental_field: str | None,
) -> list[str] | None:
    """The source columns an incremental merge matches rows on, or None when it has none.

    The pipeline picks the key the same way (`resolve_primary_keys`). The Delta writer then keeps only the key
    columns the read carries, under the names `normalize_table_column_names` gives them.
    """
    schema_columns = [field.name for field in table.schema]
    merge_keys = resolve_merge_keys(stored_keys, detected_keys, schema_columns)
    if not merge_keys:
        return None
    read_columns = compute_projected_columns(enabled_columns, detected_keys, incremental_field) or schema_columns
    batch_columns = normalize_table_column_names(pa.table({name: pa.nulls(0) for name in read_columns}))
    read_column_by_batch_name = dict(zip(batch_columns.column_names, read_columns))
    merge_columns = (read_column_by_batch_name.get(normalize_column_name(key)) for key in merge_keys)
    return list(dict.fromkeys(column for column in merge_columns if column is not None)) or None


# Stable wording BigQuery puts in a `resourcesExceeded` query failure's message. Shared between
# `_is_bigquery_resource_exceeded` and `BigQuerySource.get_non_retryable_errors` so the two sites
# stay in lockstep if BigQuery ever adjusts the phrasing.
BIGQUERY_RESOURCES_EXCEEDED_ERROR = "Resources exceeded during query execution"

# Stable wording BigQuery puts in a `billingTierLimitExceeded` query failure's message, raised as a
# 400 BadRequest from `jobs.getQueryResults` when a query's CPU-second usage relative to bytes
# billed exceeds the ratio the on-demand pricing model allows. Shared with
# `BigQuerySource.get_non_retryable_errors` so the two stay in lockstep.
BIGQUERY_ON_DEMAND_RATIO_EXCEEDED_ERROR = "exceeds the ratio supported by the on-demand pricing model"


def _is_bigquery_resource_exceeded(error: BadRequest) -> bool:
    """True for BigQuery's `resourcesExceeded` query failures.

    BigQuery raises this when a query can't run within a node's memory (for
    example a large GROUP BY or sort over a big table). It's a property of the
    customer's data volume, not something we can fix, so best-effort diagnostic
    queries should degrade gracefully instead of treating it as an actionable
    crash.
    """
    reasons = {err.get("reason") for err in (getattr(error, "errors", None) or [])}
    return "resourcesExceeded" in reasons or BIGQUERY_RESOURCES_EXCEEDED_ERROR in str(error)


def _is_bigquery_view_parse_failure(error: BadRequest) -> bool:
    """True for BigQuery's `failed to parse view` query failures.

    BigQuery raises this when the table being probed is itself a view whose definition no
    longer compiles (a column, UDF, or upstream table it references was renamed or dropped).
    See the `"failed to parse view"` key in `BigQuerySource.get_non_retryable_errors` for the
    main read path — that's a customer-side view problem we can't fix, so this best-effort
    probe should degrade gracefully instead of treating it as an actionable crash.
    """
    return "failed to parse view" in str(error)


def _has_duplicate_primary_keys(
    table: bigquery.Table,
    client: bigquery.Client,
    primary_keys: list[str] | None,
    row_filters: list[ValidatedRowFilter] | None = None,
) -> bool:
    if not primary_keys or len(primary_keys) == 0:
        return False

    try:
        key_columns = ", ".join(_BQ_QUOTER.quote(key) for key in primary_keys)
        filter_conditions, query_parameters = _bq_row_filter_conditions(row_filters, table)
        where_clause = f"WHERE {' AND '.join(filter_conditions)}" if filter_conditions else ""
        query = f"""
            SELECT {key_columns}
            FROM `{table.dataset_id}`.`{table.table_id}`
            {where_clause}
            GROUP BY {key_columns}
            HAVING COUNT(*) > 1
        """

        job_config = QueryJobConfig(query_parameters=query_parameters)
        job = client.query(query, job_config=job_config, project=table.project)

        for _ in job.result():
            return True
    except BadRequest as e:
        if _is_bigquery_resource_exceeded(e):
            # The duplicate-key probe runs a full GROUP BY over the table; on very large
            # tables BigQuery can't sort it within a node's memory and raises
            # `resourcesExceeded`. That's a data-volume limit we can't fix, and this check
            # is best-effort, so skip it quietly rather than capturing non-actionable noise
            # on every sync.
            structlog.get_logger().warning(
                "Skipping duplicate primary key check for BigQuery table %s.%s: query exceeded BigQuery memory limits",
                table.dataset_id,
                table.table_id,
            )
            return False
        if _is_bigquery_view_parse_failure(e):
            # The table being probed is itself a broken view — its own definition doesn't
            # compile, so BigQuery rejects the probe before it can even run. That's a
            # customer-side view problem this check can't fix, and this check is best-effort,
            # so skip it quietly rather than capturing non-actionable noise on every sync.
            structlog.get_logger().warning(
                "Skipping duplicate primary key check for BigQuery table %s.%s: view failed to parse",
                table.dataset_id,
                table.table_id,
            )
            return False
        capture_exception(e)
    except Exception as e:
        capture_exception(e)

    return False


def _is_missing_table_or_dataset(error: Exception) -> bool:
    """True for a table/dataset that's absent from the region the query job runs in.

    BigQuery raises a `NotFound` whose `str()` is "Not found: Table <id> was not found in
    location EU" (or "Not found: Dataset ..." / "... was not found in location ...") when the
    table was deleted or renamed after schema discovery selected it, or lives in a different
    region than the one we query. That's a user-side condition the main read path already
    surfaces non-retryably (see `BigQuerySource.get_non_retryable_errors`), so the best-effort
    row-count probe shouldn't also capture it as error-tracking noise. Distinct from the
    transient "Not found: Job" lookup race, which is retried before reaching here.
    """
    if not isinstance(error, NotFound):
        return False
    message = str(error)
    return "was not found in location" in message or "Not found: Table" in message or "Not found: Dataset" in message


def _is_permission_denied(error: Exception) -> bool:
    """True for a 403 the query job's own credentials can't clear.

    BigQuery raises a `Forbidden` for every IAM/permission/quota condition on the credentials
    running the job — denied table or dataset access, a missing Storage/Drive permission, a VPC
    Service Controls perimeter, a custom quota — the same conditions `BigQuerySource.
    get_non_retryable_errors` already enumerates at length for the main read path. The best-effort
    row-count probe runs with those same credentials, so it hits the same wall and shouldn't
    capture it as error-tracking noise too.
    """
    return isinstance(error, Forbidden)


def _get_rows_to_sync(
    table: bigquery.Table,
    client: bigquery.Client,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: typing.Any,
    logger: FilteringBoundLogger,
    incremental_field: str | None = None,
    incremental_field_type: IncrementalFieldType | None = None,
    row_filters: list[ValidatedRowFilter] | None = None,
) -> int:
    try:
        # `num_rows` is the whole-table count, so it's only a valid shortcut when nothing
        # filters the rows — row filters (like incremental) require an actual COUNT query.
        if not should_use_incremental_field and not row_filters:
            table = client.get_table(table)
            if table.num_rows:
                logger.debug(f"_get_rows_to_sync: table.num_rows={table.num_rows}")

                return table.num_rows

        inner_query, query_parameters = _get_query(
            should_use_incremental_field,
            db_incremental_field_last_value,
            table,
            incremental_field,
            incremental_field_type,
            row_filters=row_filters,
        )

        query = f"SELECT COUNT(*) FROM ({inner_query}) as t"

        job_config = QueryJobConfig(query_parameters=query_parameters)
        rows = _query_result_with_job_retry(
            client,
            query,
            job_config=job_config,
            project=table.project,
            page_size=1,
            timeout_seconds=BIGQUERY_ROW_COUNT_JOB_TIMEOUT_SECONDS,
        )
        row = next(rows, None)

        if row and len(row) > 0 and row[0] is not None:
            rows_to_sync_int = int(row[0])
            logger.debug(f"_get_rows_to_sync: rows_to_sync_int={rows_to_sync_int}")
            return rows_to_sync_int

        logger.debug("_get_rows_to_sync: No results returned. Using 0 as rows to sync")

        return 0
    except Exception as e:
        logger.debug(f"_get_rows_to_sync: Error: {e}. Using 0 as rows to sync", exc_info=e)
        if (
            not _is_missing_table_or_dataset(e)
            and not _is_permission_denied(e)
            and not isinstance(e, BigQueryJobTimeoutError)
        ):
            capture_exception(e)

        return 0


_BQ_QUOTER = BacktickIdentifierQuoter()
_CURSOR_QUOTER = BigQueryIdentifierQuoter()


def _bq_select_clause(
    enabled_columns: list[str] | None,
    primary_keys: list[str] | None,
    incremental_field: str | None,
) -> str:
    """BigQuery SELECT-list with backtick quoting and identifier allowlist.

    The cursor uses the same quoter as the WHERE and ORDER BY, so a flexible cursor name works.
    """
    projected = compute_projected_columns(enabled_columns, primary_keys, incremental_field)
    if projected is None:
        return "*"
    return ", ".join(
        _CURSOR_QUOTER.quote(column) if column == incremental_field else _BQ_QUOTER.quote(column)
        for column in projected
    )


# Map a column type category onto a BigQuery scalar-parameter type, used as a fallback
# when the column isn't found in the table schema.
_BQ_PARAM_TYPE_BY_CATEGORY = {
    ColumnTypeCategory.INTEGER: "INT64",
    ColumnTypeCategory.NUMERIC: "NUMERIC",
    ColumnTypeCategory.STRING: "STRING",
    ColumnTypeCategory.BOOLEAN: "BOOL",
    ColumnTypeCategory.DATE: "DATE",
    ColumnTypeCategory.TIMESTAMP: "TIMESTAMP",
}

_BQ_FIELD_TYPE_NORMALIZATION = {
    "INTEGER": "INT64",
    "INT64": "INT64",
    "FLOAT": "FLOAT64",
    "FLOAT64": "FLOAT64",
    "NUMERIC": "NUMERIC",
    "BIGNUMERIC": "BIGNUMERIC",
    "BOOLEAN": "BOOL",
    "BOOL": "BOOL",
    "STRING": "STRING",
    "DATE": "DATE",
    "DATETIME": "DATETIME",
    "TIMESTAMP": "TIMESTAMP",
    "TIME": "TIME",
}


def _adapt_bq_value(value: typing.Any, bq_type: str) -> typing.Any:
    """Coerce a coerced filter value to what the BigQuery client expects for `bq_type`."""
    if bq_type == "FLOAT64" and isinstance(value, Decimal):
        return float(value)
    if bq_type == "DATETIME" and isinstance(value, datetime) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def _bq_row_filter_conditions(
    row_filters: list[ValidatedRowFilter] | None,
    bq_table: bigquery.Table,
) -> tuple[list[str], list[bigquery.ScalarQueryParameter]]:
    """Build row-filter SQL conditions + bound BigQuery scalar parameters.

    Columns are quoted; values leave only as named params (`@row_filter_i`, or
    `@row_filter_i_j` per element for IN). The param type follows the column's actual
    BigQuery type so DATETIME vs TIMESTAMP don't mismatch.
    """
    if not row_filters:
        return [], []

    column_field_types = {field.name: field.field_type for field in bq_table.schema}
    conditions: list[str] = []
    parameters: list[bigquery.ScalarQueryParameter] = []
    for index, row_filter in enumerate(row_filters):
        quoted = _BQ_QUOTER.quote(row_filter.column)
        bq_type = _BQ_FIELD_TYPE_NORMALIZATION.get(
            column_field_types.get(row_filter.column, "").upper()
        ) or _BQ_PARAM_TYPE_BY_CATEGORY.get(row_filter.category, "STRING")

        if is_multi_value_operator(row_filter.operator):
            placeholders = []
            for position, element in enumerate(row_filter.value):
                name = f"row_filter_{index}_{position}"
                placeholders.append(f"@{name}")
                parameters.append(bigquery.ScalarQueryParameter(name, bq_type, _adapt_bq_value(element, bq_type)))
            conditions.append(f"{quoted} {row_filter.operator} ({', '.join(placeholders)})")
        else:
            name = f"row_filter_{index}"
            conditions.append(f"{quoted} {row_filter.operator} @{name}")
            parameters.append(bigquery.ScalarQueryParameter(name, bq_type, _adapt_bq_value(row_filter.value, bq_type)))
    return conditions, parameters


def _format_incremental_cursor_literal(
    last_value: datetime | date,
    incremental_field: str,
    incremental_field_type: IncrementalFieldType,
    bq_table: bigquery.Table,
) -> str:
    """Render the incremental cursor bound as a SQL literal matching the column's live type.

    The `incremental_field_type` recorded at source setup can lag the column's actual BigQuery
    type — a column retyped in BigQuery after schema discovery — so drive formatting off the live
    schema, falling back to the stored type when the column isn't in it:
      - DATE: date component only. A datetime literal (`1970-01-01T00:00:00`) can't be cast to DATE.
      - DATETIME: timezone-naive. The type is tz-naive and rejects an offset literal.
      - TIMESTAMP: keep the offset. The type is timezone-aware.
    """
    column_field_types = {field.name: field.field_type for field in bq_table.schema}
    actual_type = _BQ_FIELD_TYPE_NORMALIZATION.get(column_field_types.get(incremental_field, "").upper())

    if isinstance(last_value, datetime):
        if actual_type == "DATE":
            return f"'{last_value.date().isoformat()}'"
        naive = actual_type == "DATETIME" or (
            actual_type is None and incremental_field_type == IncrementalFieldType.DateTime
        )
        if naive and last_value.tzinfo is not None:
            last_value = last_value.replace(tzinfo=None)
        return f"'{last_value.isoformat()}'"

    # A plain `date` cursor casts cleanly to DATE, DATETIME, and TIMESTAMP alike.
    return f"'{last_value.isoformat()}'"


def _get_query(
    should_use_incremental_field: bool,
    db_incremental_field_last_value: typing.Any,
    bq_table: bigquery.Table,
    incremental_field: str | None = None,
    incremental_field_type: IncrementalFieldType | None = None,
    enabled_columns: list[str] | None = None,
    primary_keys: list[str] | None = None,
    row_filters: list[ValidatedRowFilter] | None = None,
) -> tuple[str, list[bigquery.ScalarQueryParameter]]:
    select_clause = _bq_select_clause(enabled_columns, primary_keys, incremental_field)
    table_ref = f"`{bq_table.dataset_id}`.`{bq_table.table_id}`"
    filter_conditions, query_parameters = _bq_row_filter_conditions(row_filters, bq_table)

    if should_use_incremental_field:
        if incremental_field is None or incremental_field_type is None:
            raise ValueError("incremental_field and incremental_field_type can't be None")

        if db_incremental_field_last_value is None:
            last_value: int | datetime | date | str = incremental_type_to_initial_value(incremental_field_type)
        else:
            last_value = db_incremental_field_last_value

        if isinstance(last_value, date):
            last_value = _format_incremental_cursor_literal(
                last_value, incremental_field, incremental_field_type, bq_table
            )
        elif isinstance(last_value, bool) or not isinstance(last_value, int | float | Decimal):
            # The cursor goes into the SQL as a bare literal, so anything but a number could be SQL.
            raise ValueError(BIGQUERY_UNSUPPORTED_CURSOR_ERROR)

        operator = incremental_type_to_operator(incremental_field_type)
        quoted_field = _CURSOR_QUOTER.quote(incremental_field)
        conditions = [f"{quoted_field} {operator} {last_value}", *filter_conditions]
        query = f"SELECT {select_clause} FROM {table_ref} WHERE {' AND '.join(conditions)} ORDER BY {quoted_field} ASC"
        return query, query_parameters

    if filter_conditions:
        return f"SELECT {select_clause} FROM {table_ref} WHERE {' AND '.join(filter_conditions)}", query_parameters

    return f"SELECT {select_clause} FROM {table_ref}", query_parameters


# BigQuery's job-metadata store is eventually consistent: `client.query()` inserts a job and then
# reads it straight back. When the auto-retried `jobs.insert` loses its first response, the retry
# hits a 409 whose recovery `get_job` momentarily 404s for the job it just created (surfacing as
# `NotFound: ... Not found: Job <project>:<id>`). The race clears within moments, so retry a few
# times before surfacing the error.
_JOB_NOT_FOUND_MAX_ATTEMPTS = 4
_JOB_NOT_FOUND_RETRY_BACKOFF_SECONDS = 0.5

_T = typing.TypeVar("_T")


def _is_transient_job_not_found(error: NotFound) -> bool:
    """True for BigQuery's transient "Job ... not found" lookup race.

    Must be distinguished from a genuine `NotFound` — a missing dataset/table, or a dataset absent
    from the queried region — that no retry can fix (and which is deliberately treated as
    non-retryable elsewhere), so match only the job-lookup wording, never "Not found: Dataset" /
    "Not found: Table" / "was not found in location".
    """
    message = str(error)
    return "Not found: Job" in message or "Job not found" in message


def _with_job_not_found_retry(operation: Callable[[], _T]) -> _T:
    """Run `operation`, retrying BigQuery's transient job-metadata race.

    `client.query()` inserts a job and reads it straight back (its post-insert `get_job` reload, or
    the reload `job.result()` does while awaiting completion), and that read can momentarily 404 for
    the job it just created. The race clears within moments, so retry a few times. A genuine
    `NotFound` (missing dataset/table) is not the race and surfaces immediately.
    """
    attempt = 0
    while True:
        try:
            return operation()
        except NotFound as e:
            attempt += 1
            if not _is_transient_job_not_found(e) or attempt >= _JOB_NOT_FOUND_MAX_ATTEMPTS:
                raise
            structlog.get_logger().warning(
                "Retrying BigQuery query after transient job-not-found (attempt %s/%s): %s",
                attempt,
                _JOB_NOT_FOUND_MAX_ATTEMPTS,
                e,
            )
            time.sleep(_JOB_NOT_FOUND_RETRY_BACKOFF_SECONDS * attempt)


def _run_destination_query_with_job_retry(
    client: bigquery.Client,
    query: str,
    *,
    destination_table: bigquery.Table,
    query_parameters: list[bigquery.ScalarQueryParameter],
    project: str,
) -> None:
    """Run a copy-into-temp-table query, retrying BigQuery's transient job-metadata race.

    The 404 is raised from inside `client.query()` (its post-insert `get_job` reload), so recovering
    means creating a fresh job — retrying `job.result()` alone can't. Re-running writes the same
    temp table, so `WRITE_TRUNCATE` keeps a retry — or a stale table left behind by a lost first
    attempt — idempotent instead of tripping the default empty-table check.
    """
    job_config = QueryJobConfig(
        destination=destination_table,
        query_parameters=query_parameters,
        write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
    )

    def _run() -> None:
        job = client.query(query, job_config=job_config, project=project, retry=BIGQUERY_QUERY_CREATE_RETRY)
        _wait_for_job(job, timeout_seconds=BIGQUERY_COPY_JOB_TIMEOUT_SECONDS, job_retry=BIGQUERY_QUERY_JOB_RETRY)

    _with_job_not_found_retry(_run)


def _query_result_with_job_retry(
    client: bigquery.Client,
    query: str,
    *,
    job_config: QueryJobConfig,
    project: str,
    page_size: int | None = None,
    timeout_seconds: float | None = None,
) -> RowIterator:
    """Run a read-only query and return its row iterator, retrying the transient job-metadata race.

    The read-path counterpart to `_run_destination_query_with_job_retry`: the same post-insert
    `get_job` 404 can hit any `client.query()`, so a plain COUNT can fail with `NotFound: ... Not
    found: Job ...` the same way the copy queries do. Re-running a read-only query just inserts a
    fresh job, so retrying is safe; row fetching on the returned iterator stays lazy.
    """

    def _run() -> RowIterator:
        job = client.query(query, job_config=job_config, project=project, retry=BIGQUERY_QUERY_CREATE_RETRY)
        if timeout_seconds is None:
            return job.result(page_size=page_size, job_retry=BIGQUERY_QUERY_JOB_RETRY)
        return _wait_for_job(
            job, timeout_seconds=timeout_seconds, page_size=page_size, job_retry=BIGQUERY_QUERY_JOB_RETRY
        )

    return _with_job_not_found_retry(_run)


class BigQueryImplementation(SQLSourceImplementation[BigQuerySourceConfig, bigquery.Client, Any]):
    """BigQuery driver implementation paired with `BigQuerySource`.

    `CursorT` is `Any`: BigQuery has no DB-API cursor and does not satisfy
    `_CursorLike`. Streaming and partition sizing run against the
    `bigquery.Client` + `bigquery.Table` objects directly, not via a
    shared `cursor.execute(...)` flow, so the base class's `cursor`-based
    partition / chunk math is bypassed here.
    """

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    @contextmanager
    def connect(self, config: BigQuerySourceConfig, *, team_id: int | None = None) -> Iterator[bigquery.Client]:
        auth = resolve_bigquery_auth(config, team_id)
        # Without a custom region the client is built with `location=None`, so discovery
        # query jobs default to the US multi-region and miss datasets in other regions.
        # Auto-detect the dataset's location so discovery runs where the data lives.
        region = _resolve_region(config) or _detect_dataset_region(config, auth)
        with bigquery_client(auth.project_id, region, auth.credentials) as bq:
            yield bq

    # ------------------------------------------------------------------
    # Listing — batch queries run once during `get_schemas`
    # ------------------------------------------------------------------

    def get_columns(
        self,
        conn: bigquery.Client,
        config: BigQuerySourceConfig,
        names: list[str] | None,
    ) -> dict[str, list[tuple[str, str, bool]]]:
        schema_list: dict[str, list[tuple[str, str, bool]]] = collections.defaultdict(list)

        try:
            # `conn.query()` eagerly creates the BigQuery job (POST .../jobs) and triggers the
            # lazy service-account token refresh, so a `Forbidden` (e.g. missing
            # `bigquery.jobs.create`) or auth failure surfaces here rather than at `result()`.
            # Both calls must sit inside the try so a permission-denied account degrades to
            # "no new schemas" instead of crashing schema discovery.
            # Qualify INFORMATION_SCHEMA with the project: when the dataset lives in a different
            # project than the service account (the `dataset_project` option), the client's default
            # project and the job's billing project diverge, and BigQuery can't resolve an unqualified
            # `dataset.INFORMATION_SCHEMA.*` — it rejects the job with "ProjectId must be non-empty".
            # The backtick-quoted identifier must close after the dataset, not after `INFORMATION_SCHEMA.COLUMNS`
            # — quoting the whole path as one identifier (like a regular `project.dataset.table` reference)
            # stops BigQuery from resolving the trailing segments as the INFORMATION_SCHEMA view, which
            # raises the same "ProjectId must be non-empty" error this qualification was meant to fix.
            project = _resolve_query_project(config, conn.project)
            qualified_dataset = f"{project}.{_resolve_dataset_id(config)}"
            query = conn.query(
                f"SELECT table_name, column_name, data_type, is_nullable FROM `{qualified_dataset}`.INFORMATION_SCHEMA.COLUMNS ORDER BY table_name ASC",
                project=project,
            )
            rows = query.result()
        except Forbidden:
            structlog.get_logger().warning(
                "Could not obtain new schemas from BigQuery due to missing permissions on '%s.INFORMATION_SCHEMA.COLUMNS'",
                config.dataset_id,
            )
            return {}
        except NotFound as e:
            structlog.get_logger().warning(
                "BigQuery dataset '%s' not found during schema discovery: %s", config.dataset_id, e
            )
            raise BigQueryDatasetNotFoundError(BIGQUERY_DATASET_NOT_FOUND_ERROR) from e
        except BadRequest as e:
            # A bad project/dataset ID surfaces as "400 Invalid project ID ..." / "Invalid dataset ID
            # ...", or as "400 ... ProjectId must be non-empty" when the value carries an underscore
            # (a character project IDs forbid). Convert it to an actionable message; anything else is a
            # genuine BadRequest we leave to propagate (including the transient job-internal-error the
            # query retry predicate covers).
            message = str(e)
            if (
                "Invalid dataset ID" not in message
                and "Invalid project ID" not in message
                and "ProjectId must be non-empty" not in message
            ):
                raise
            structlog.get_logger().warning(
                "BigQuery rejected an invalid project/dataset ID during schema discovery: %s", e
            )
            raise BigQueryInvalidIdentifierError(BIGQUERY_INVALID_IDENTIFIER_ERROR) from e
        except TypeError as e:
            # See `BigQueryTokenRefreshError`: google-auth raises an opaque
            # `TypeError: string indices must be integers` when the OAuth token endpoint
            # returns a non-JSON-object 200. Anything else is a genuine bug — let it propagate.
            if "string indices must be integers" not in str(e):
                raise
            raise BigQueryTokenRefreshError(
                f"{BIGQUERY_TOKEN_RESPONSE_ERROR}. Please re-upload your service account key file and verify its token_uri."
            ) from e
        except RefreshError as e:
            # google-auth rejects the service-account grant here with an `invalid_grant`
            # `RefreshError` whose `str()` is an opaque tuple repr. Surface the actionable message
            # instead of leaking it to the wizard. Other RefreshErrors (offline token_uri, transient
            # token-endpoint failures) carry their own diagnoses, so let them propagate unchanged.
            if "invalid_grant" not in str(e):
                raise
            raise BigQueryCredentialsRejectedError(
                "Your BigQuery service account credentials were rejected by Google (invalid_grant). "
                "The key may have been rotated or revoked, or the service account deleted. "
                "Please upload a new Google Cloud JSON key file."
            ) from e

        for row in rows:
            schema_list[row.table_name].append((row.column_name, row.data_type, row.is_nullable == "YES"))

        # Filter out PostHog's own temp destination tables — they live in
        # the user's dataset only because BigQuery's Storage API can't
        # stream views/materialized views without copying to a real table
        # first.
        temp_prefix = build_destination_table_prefix(None)
        schema_list = {k: v for k, v in schema_list.items() if not k.startswith(temp_prefix)}

        if names is not None:
            names_set = set(names)
            schema_list = {k: v for k, v in schema_list.items() if k in names_set}

        return dict(schema_list)

    def get_primary_keys(
        self,
        conn: bigquery.Client,
        config: BigQuerySourceConfig,
        tables: list[str],
    ) -> dict[str, list[str] | None]:
        if not tables:
            return {}

        project = _resolve_query_project(config, conn.project)
        dataset_id = _resolve_dataset_id(config)

        # Join against INFORMATION_SCHEMA.COLUMNS so a PK constraint that
        # references a column already dropped (stale metadata between
        # constraint and column catalogs) doesn't leak into
        # `detected_primary_keys` and corrupt downstream dedup.
        #
        # KEY_COLUMN_USAGE.column_name is sometimes returned as
        # `<table>.<column>` and sometimes plain `<column>` depending on
        # the BigQuery region / metadata version, hence the
        # `removeprefix` below — the JOIN has to tolerate both shapes or
        # half the rows get dropped.
        # Project-qualify the dataset (see `get_columns`): an unqualified `dataset.INFORMATION_SCHEMA.*`
        # fails with "ProjectId must be non-empty" when the dataset lives in a different project.
        qualified_dataset = f"{project}.{dataset_id}"
        query = f"""
        SELECT tc.table_name, kcu.column_name
        FROM `{qualified_dataset}`.INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
        JOIN `{qualified_dataset}`.INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
        ON tc.constraint_name = kcu.constraint_name
        JOIN `{qualified_dataset}`.INFORMATION_SCHEMA.COLUMNS c
        ON kcu.table_name = c.table_name
        AND (
            kcu.column_name = c.column_name
            OR kcu.column_name = CONCAT(kcu.table_name, '.', c.column_name)
        )
        WHERE tc.constraint_type = 'PRIMARY KEY'
        """

        constraint_pks: dict[str, list[str]] = collections.defaultdict(list)
        try:
            job = conn.query(query, job_config=QueryJobConfig(), project=project)
            for row in job.result():
                table_name = row["table_name"]
                col_name = row["column_name"].removeprefix(f"{table_name}.")
                constraint_pks[table_name].append(col_name)
        except Exception as e:
            structlog.get_logger().warning("Failed to detect primary keys for BigQuery schemas", exc_info=e)
            return {}

        tables_set = set(tables)
        return {table_name: pks for table_name, pks in constraint_pks.items() if table_name in tables_set}

    def get_leading_index_columns(
        self,
        conn: bigquery.Client,
        config: BigQuerySourceConfig,
        tables: list[str],
    ) -> dict[str, set[str]] | None:
        """Return columns that act as the leading "index" per BigQuery table.

        BigQuery doesn't have B-tree indexes; predicate pushdown for `WHERE col >= …`
        is accelerated by:
          - The partition column (INFORMATION_SCHEMA.COLUMNS.is_partitioning_column = 'YES')
          - The leading clustering column (clustering_ordinal_position = 1)
        Both are equally effective for skipping data, so we treat both as indexed.

        Returns None on discovery failure so callers default to no warning. Tables
        without partitioning or clustering map to an empty set so the UI warns for
        them.
        """
        if not tables:
            return {}

        try:
            result: dict[str, set[str]] = {table: set() for table in tables}

            project = _resolve_query_project(config, conn.project)

            # Project-qualify the dataset (see `get_columns`): an unqualified `dataset.INFORMATION_SCHEMA.*`
            # fails with "ProjectId must be non-empty" when the dataset lives in a different project.
            query = f"""
            SELECT table_name, column_name
            FROM `{project}.{_resolve_dataset_id(config)}`.INFORMATION_SCHEMA.COLUMNS
            WHERE is_partitioning_column = 'YES'
               OR clustering_ordinal_position = 1
            """

            job = conn.query(query, job_config=QueryJobConfig(), project=project)
            for row in job.result():
                table_name = row["table_name"]
                if table_name in result:
                    result[table_name].add(row["column_name"])
        except Exception as e:
            structlog.get_logger().warning("Failed to detect partitioning/clustering for BigQuery schemas", exc_info=e)
            return None

        return result

    def get_incremental_filter(self) -> IncrementalFieldFilter:
        return filter_bigquery_incremental_fields

    # ------------------------------------------------------------------
    # Pipeline build — the dlt `SourceResponse` for a single table
    # ------------------------------------------------------------------

    def build_pipeline(self, config: BigQuerySourceConfig, inputs: SourceInputs) -> SourceResponse:
        auth = resolve_bigquery_auth(config, inputs.team_id)

        region = _resolve_region(config)
        dataset_project_id = _resolve_dataset_project_id(config)
        project_id = auth.project_id
        destination_table_dataset_id = _resolve_dataset_id(config)

        if (
            config.temporary_dataset
            and config.temporary_dataset.enabled
            and config.temporary_dataset.temporary_dataset_id is not None
            and _normalize_identifier(config.temporary_dataset.temporary_dataset_id) != ""
        ):
            destination_table_dataset_id = _normalize_identifier(config.temporary_dataset.temporary_dataset_id)

        # Including the schema ID in table prefix ensures we only delete tables
        # from this schema, and that if we fail we will clean up any previous
        # execution's tables.
        # Table names in BigQuery can have up to 1024 bytes, so we can be pretty
        # relaxed with using a relatively long UUID as part of the prefix.
        destination_table_prefix = build_destination_table_prefix(inputs.schema_id)

        destination_table = f"{project_id}.{destination_table_dataset_id}.{destination_table_prefix}_{inputs.job_id.replace('-', '_')}_{str(datetime.now().timestamp()).replace('.', '')}"

        delete_all_temp_destination_tables(
            dataset_id=destination_table_dataset_id,
            table_prefix=destination_table_prefix,
            project_id=project_id,
            location=region,
            dataset_project_id=dataset_project_id,
            credentials=auth.credentials,
            logger=inputs.logger,
        )

        try:
            return self._build_source_response(
                config=config,
                inputs=inputs,
                region=region,
                dataset_project_id=dataset_project_id,
                bq_destination_table_id=destination_table,
                auth=auth,
                rest_api_version=_bigquery_rest_api_version(inputs.api_version),
            )
        finally:
            # Delete the destination table (if it exists) after we're done with it. A transient
            # token-refresh failure here (e.g. a 502 from Google's OAuth endpoint) must not turn
            # an otherwise-successful sync into a failure — retrying the whole sync just to retry
            # this delete is wasteful. This must NOT swallow a genuine permission denial: this
            # table holds a real materialized copy of the customer's data, so if we can't delete
            # it we need the sync to keep failing (via the "Access Denied:" key in
            # `get_non_retryable_errors`) rather than silently leaving readable copies to
            # accumulate on every run.
            try:
                delete_table(
                    table_id=destination_table,
                    project_id=project_id,
                    location=region,
                    credentials=auth.credentials,
                )
                inputs.logger.info(f"Deleting bigquery temp destination table: {destination_table}")
            except RefreshError as e:
                # `invalid_grant` (rejected credentials) is not transient — `_build_source_response`
                # authenticates with the same credentials, so genuinely dead credentials need to keep
                # propagating to the sync-path classifier rather than being silently swallowed here.
                if "invalid_grant" in str(e):
                    raise
                inputs.logger.warning(f"Skipping cleanup of bigquery destination table {destination_table}: {e}")
            except Forbidden as e:
                # BigQuery rejects the delete with a 403 reading "Project #<id> has been deleted."
                # when the customer's whole GCP project was removed after the sync started. Unlike
                # the genuine permission denial the comment above guards against, there's no
                # readable copy left to protect here — the project, dataset, and table are all
                # already gone — so retrying only repeats the identical failure forever. Matched on
                # the stable wording, not the volatile project number.
                if "has been deleted" not in str(e):
                    raise
                inputs.logger.warning(f"Skipping cleanup of bigquery destination table {destination_table}: {e}")

    def _build_source_response(
        self,
        config: BigQuerySourceConfig,
        inputs: SourceInputs,
        region: str | None,
        dataset_project_id: str | None,
        bq_destination_table_id: str,
        auth: BigQueryAuthInfo,
        rest_api_version: str = BIGQUERY_API_VERSION_V2,
        partition_size_bytes: int = DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES,
    ) -> SourceResponse:
        """Produce a pipeline source for BigQuery.

        Iterates rows in `pyarrow.Table` chunks using BigQuery's Storage API
        for higher quota and lower cost vs. row-by-row reads.
        """
        table_name = inputs.schema_name
        if not table_name:
            raise ValueError("Table name is missing")

        should_use_incremental_field = inputs.should_use_incremental_field
        incremental_field = inputs.incremental_field if should_use_incremental_field else None
        incremental_field_type = inputs.incremental_field_type if should_use_incremental_field else None
        db_incremental_field_last_value = (
            inputs.db_incremental_field_last_value if should_use_incremental_field else None
        )
        enabled_columns = inputs.enabled_columns
        row_filters = inputs.row_filters
        logger = inputs.logger

        project_id = auth.project_id
        location = region
        credentials = auth.credentials

        project_id_for_dataset = dataset_project_id or project_id
        name = NamingConvention.normalize_identifier(table_name)
        fully_qualified_table_name = f"{project_id_for_dataset}.{_resolve_dataset_id(config)}.{table_name}"

        with bigquery_client(
            project_id=project_id,
            location=location,
            credentials=credentials,
            api_version=rest_api_version,
        ) as bq_client:
            bq_table = bq_client.get_table(fully_qualified_table_name)
            primary_keys = _get_primary_keys_for_table(bq_table, bq_client)
            partition_settings = _get_partition_settings(bq_table, bq_client, partition_size_bytes=partition_size_bytes)
            # Only an incremental sync merges, so it is the only sync that reads the probe result.
            merge_keys = (
                _get_merge_keys(inputs.primary_keys, primary_keys, bq_table, enabled_columns, incremental_field)
                if inputs.sync_type == ExternalDataSchemaSyncType.INCREMENTAL
                else None
            )
            has_duplicate_keys = _has_duplicate_primary_keys(bq_table, bq_client, merge_keys, row_filters)
            rows_to_sync = _get_rows_to_sync(
                bq_table,
                bq_client,
                should_use_incremental_field,
                db_incremental_field_last_value,
                logger,
                incremental_field,
                incremental_field_type,
                row_filters=row_filters,
            )

        def get_rows(max_table_size: int) -> collections.abc.Iterator[pa.Table]:
            with bigquery_client(
                project_id=project_id,
                location=location,
                credentials=credentials,
                api_version=rest_api_version,
            ) as bq_client:
                bq_table = bq_client.get_table(fully_qualified_table_name)

                # Query path projects into the temp table; direct-storage path projects via
                # `selected_fields` on the read session.
                projected_columns = compute_projected_columns(enabled_columns, primary_keys, incremental_field)
                storage_selected_fields: list[str] | None = None

                if should_use_incremental_field:
                    # This is only done because incremental syncs require progress tracking.
                    # This requirement means we need to enforce an order, as otherwise
                    # progress could move ahead of the current stream. Thus, we need to run
                    # a query job that moves all the data in `incremental_field` order to a
                    # temporary table given by `bq_destination_table_id`.
                    # TODO: Think about whether this is at all necessary. We (and our users)
                    # are paying a (potentially high) cost to run this query job and store
                    # this data, when we could instead give up tracking and read it.
                    query, query_parameters = _get_query(
                        should_use_incremental_field,
                        db_incremental_field_last_value,
                        bq_table,
                        incremental_field,
                        incremental_field_type,
                        enabled_columns=enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                    )

                    destination_table = bigquery.Table(bq_destination_table_id)
                    _run_destination_query_with_job_retry(
                        bq_client,
                        query,
                        destination_table=destination_table,
                        query_parameters=query_parameters,
                        project=bq_table.project,
                    )

                    bq_table = bq_client.get_table(destination_table)

                elif bq_table.table_type in ("VIEW", "MATERIALIZED_VIEW", "EXTERNAL") or row_filters:
                    # BigQuery storage API does not support reading directly from views or
                    # materialized views, nor can it apply row filters. So, similarly to
                    # incremental runs, we copy the (optionally filtered) results to a temporary
                    # table first, then read that table via the storage API.
                    query, query_parameters = _get_query(
                        should_use_incremental_field,
                        db_incremental_field_last_value,
                        bq_table,
                        incremental_field,
                        incremental_field_type,
                        enabled_columns=enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                    )

                    destination_table = bigquery.Table(bq_destination_table_id)
                    _run_destination_query_with_job_retry(
                        bq_client,
                        query,
                        destination_table=destination_table,
                        query_parameters=query_parameters,
                        project=bq_table.project,
                    )

                    bq_table = bq_client.get_table(destination_table)

                else:
                    if projected_columns is not None:
                        storage_selected_fields = projected_columns

                requested_session = bigquery_storage.ReadSession(
                    table=bq_table.to_bqstorage(),
                    data_format=bigquery_storage.DataFormat.ARROW,
                    read_options=bigquery_storage.ReadSession.TableReadOptions(
                        selected_fields=storage_selected_fields or [],
                        arrow_serialization_options=bigquery_storage.ArrowSerializationOptions(
                            # LZ4 offers a good trade-off of low resource usage for compression, so
                            # as an initial value without further testing it should do fine. That being said,
                            # TODO: Evaluate if ZSTD is a better alternative for our use case.
                            buffer_compression=bigquery_storage.ArrowSerializationOptions.CompressionCodec.LZ4_FRAME
                        ),
                    ),
                )
                with bigquery_storage_read_client(credentials=credentials) as bq_storage:
                    read_session = bq_storage.create_read_session(
                        parent="projects/{}".format(bq_table.project),
                        read_session=requested_session,
                        # TODO: Currently, single stream. Could multi-thread here for performance.
                        max_stream_count=1,
                        retry=BIGQUERY_CREATE_READ_SESSION_RETRY,
                    )

                    if not read_session.streams:
                        # Empty table, nothing to read
                        return

                    stream_name = read_session.streams[0].name
                    read_rows_stream = bq_storage.read_rows(stream_name, retry=BIGQUERY_READ_ROWS_RETRY)
                    rows_iterator = read_rows_stream.rows()

                    record_batches = []
                    table_size_bytes = 0
                    pages = _pages_with_idle_timeout(
                        iter(rows_iterator.pages),
                        timeout_seconds=BIGQUERY_READ_ROWS_IDLE_TIMEOUT_SECONDS,
                        end_read=bq_storage.transport.close,
                    )
                    for page in pages:
                        record_batch = page.to_arrow()

                        try:
                            record_batch.validate(full=True)
                        except pa.ArrowInvalid:
                            raise pa.ArrowInvalid("Invalid record batch") from None

                        # TODO: Perhaps we should support slicing record batches like we do in batch exports.
                        table_size_bytes += record_batch.get_total_buffer_size()
                        record_batches.append(record_batch)

                        if table_size_bytes > max_table_size:
                            yield pa.Table.from_batches(record_batches)
                            record_batches = []
                            table_size_bytes = 0

                    if record_batches:
                        yield pa.Table.from_batches(record_batches)

        return SourceResponse(
            name=name,
            items=lambda: get_rows(DEFAULT_TABLE_SIZE_BYTES),
            primary_keys=primary_keys,
            partition_count=partition_settings.partition_count if partition_settings else None,
            partition_size=partition_settings.partition_size if partition_settings else None,
            rows_to_sync=rows_to_sync,
            has_duplicate_primary_keys=has_duplicate_keys,
            # The ordered query writes a temporary table, and the read of a table has no order.
            sort_mode=None,
        )
