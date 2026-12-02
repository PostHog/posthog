import re
import enum
import json
import uuid
import typing
import asyncio
import datetime as dt
import dataclasses

from django.conf import settings

import posthoganalytics
from asgiref.sync import async_to_sync
from structlog.contextvars import bind_contextvars
from structlog.types import FilteringBoundLogger
from temporalio import activity, exceptions, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, SearchAttributes, WorkflowIDReusePolicy
from temporalio.exceptions import TimeoutType, WorkflowAlreadyStartedError
from temporalio.workflow import ParentClosePolicy, start_child_workflow

# TODO: remove dependency
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models.utils import strip_null_bytes
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.client import sync_connect
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.schedule import trigger_schedule_buffer_one
from posthog.temporal.common.utils import APP_DB_ERROR_PREFIX, READ_ONLY_TRANSACTION_PHRASE
from posthog.temporal.utils import CDPProducerWorkflowInputs, ExternalDataWorkflowInputs
from posthog.usage_ingestion.client import UsageRecord, areport_usage
from posthog.utils import get_machine_id

from products.data_warehouse.backend.facade.api import create_warehouse_templates_for_source, update_external_job_status
from products.managed_warehouse.backend.facade.temporal import (
    DataImportsDuckLakeCopyInputs,
    DuckLakeCopyDataImportsWorkflow,
    DuckLakeRegisterDataImportsInputs,
    DuckLakeRegisterDataImportsWorkflow,
    build_register_data_imports_workflow_id,
)
from products.warehouse_sources.backend.ad_hoc_sync import resume_schedule_after_ad_hoc_run
from products.warehouse_sources.backend.billing import billed_usage_for_job
from products.warehouse_sources.backend.facade.contracts import SOURCE_CREDENTIALS_MISSING_ERROR
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    AUTO_DISABLED_JOB_ERROR,
    DUPLICATE_PRIMARY_KEY_DISABLED_MESSAGE,
    MISSING_PRIMARY_KEY_DISABLED_MESSAGE,
    UNSUPPORTED_SYNC_TYPE_DISABLED_MESSAGE,
    UNSUPPORTED_SYNC_TYPE_ERROR,
    WORKER_RESTART_ERROR_MESSAGE,
    ExternalDataSchema,
    update_should_sync,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.ssh_tunnel import SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR
from products.warehouse_sources.backend.self_managed_access import ADOPTION_ACCESS_ERROR
from products.warehouse_sources.backend.temporal.data_imports.external_product_hooks import (
    EmitSignalsActivityInputs,
    PersonPropertySyncActivityInputs,
)
from products.warehouse_sources.backend.temporal.data_imports.metrics import (
    CANCELLED_METRIC_STATUS,
    failure_streak_label,
    get_data_import_finished_metric,
    get_fast_returned_run_metric,
    get_import_handoffs_per_run_metric,
    get_organization_deactivated_skipped_metric,
    get_retry_budget_reduced_metric,
    get_run_deferred_metric,
    get_v3_lock_skipped_metric,
    get_version_check_skipped_metric,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    DUPLICATE_PRIMARY_KEYS_ERROR,
    MISSING_PRIMARY_KEYS_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    is_warehouse_bucket_error,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.ops import (
    OBJECT_STORE_TRANSIENT_MESSAGE,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.typings import PipelineResult
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.sync_lock import (
    release_v3_pipeline_lock,
)
from products.warehouse_sources.backend.temporal.data_imports.post_import_job import (
    PostImportWorkflow,
    PostImportWorkflowInputs,
    build_post_import_workflow_id,
)
from products.warehouse_sources.backend.temporal.data_imports.retry_limits import (
    GIVE_UP_AFTER_FAILED_RUNS,
    MAX_RESUMABLE_SOURCE_RETRIES_PRODUCTION,
    import_retry_budget,
)
from products.warehouse_sources.backend.temporal.data_imports.row_tracking import finish_row_tracking, get_rows
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ResumableSource,
    error_message_matches,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.errors import TRANSIENT_EGRESS_PROXY_ERRORS
from products.warehouse_sources.backend.temporal.data_imports.sources.common.http.retry_policy import RetryableHTTPError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    SOURCE_HOST_NOT_ALLOWED_ERROR,
    SSH_TUNNEL_HOST_NOT_ALLOWED_ERROR,
    TEMPORARY_HOST_RESOLUTION_PREFIX,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.rest_client import (
    RESTClientRetryableError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import UNKNOWN_RESOURCE_PREFIX
from products.warehouse_sources.backend.temporal.data_imports.util import with_internal_db_retries
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.acquire_v3_lock import (
    AcquireV3LockActivityInputs,
    CheckPipelineVersionActivityInputs,
    ReleaseV3LockActivityInputs,
    acquire_v3_pipeline_lock_activity,
    check_pipeline_version_activity,
    release_v3_pipeline_lock_activity,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.calculate_table_size import (
    CalculateTableSizeActivityInputs,
    calculate_table_size_activity,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.check_billing_limits import (
    CheckBillingLimitsActivityInputs,
    check_billing_limits_activity,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.compute_table_statistics import (
    ComputeTableStatisticsInputs,
    ComputeTableStatisticsWorkflow,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.create_job_model import (
    CreateExternalDataJobModelActivityInputs,
    create_external_data_job_model_activity,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.enrich_table_semantics import (
    EnrichTableSemanticsInputs,
    EnrichTableSemanticsWorkflow,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.import_data_sync import (
    POSTHOG_DATABASE_UNAVAILABLE_MESSAGE,
    ImportDataActivityInputs,
    import_data_activity_sync,
)
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.repartition_table import (
    RepartitionActivityInputs,
    maybe_repartition_table_activity,
)

LOGGER = get_logger(__name__)

# Cap retries at 3 in local dev so failing syncs don't loop for tens of minutes while developers
# iterate; prod cadence is unchanged. Defined at module level so tests can patch them to keep the
# expensive retry-exhaustion paths fast.
MAX_RESUMABLE_SOURCE_RETRIES = 3 if settings.DEBUG else MAX_RESUMABLE_SOURCE_RETRIES_PRODUCTION
MAX_INCREMENTAL_SOURCE_RETRIES = 3 if settings.DEBUG else 9
# A rewrite that stops for a worker shutdown resumes on its next attempt, and each stop uses one
# attempt. When the attempts end, the sync merges on the old layout, and that merge can remove source
# files the rewrite already copied, which discards its progress. A long rewrite on a fleet that
# deploys often therefore needs the same room as a resumable import.
MAX_REPARTITION_ACTIVITY_ATTEMPTS = MAX_RESUMABLE_SOURCE_RETRIES

# The import activity returns a hand-off result when its worker shuts down, and the workflow runs
# it again. The bound stops a run that no worker keeps long enough to finish. It is far above the
# retry caps because a hand-off loses at most the batch in progress, where a failure can lose more.
MAX_IMPORT_HANDOFFS = 200
# A worker that got the shutdown signal takes no new activity, so each wait lets the rollout move
# on and lowers the chance that the next worker also stops. The wait doubles while executions
# keep ending early, and goes back to the first value after one that ran for a time.
IMPORT_HANDOFF_FIRST_DELAY = dt.timedelta(seconds=5)
IMPORT_HANDOFF_MAX_DELAY = dt.timedelta(seconds=60)
IMPORT_HANDOFF_SETTLED_AFTER = dt.timedelta(minutes=5)
FREE_IMPORT_HANDOFFS_PATCH_ID = "data-imports-free-handoffs-2026-10"

IMPORT_NON_RETRYABLE_ERROR_TYPES = ["NonRetryableException", "BillingLimitsWillBeReachedException"]

MISSING_INTEGRATION_MESSAGE = (
    "The connected account for this source is no longer available — it may have been disconnected. "
    "Please reconnect the source's account."
)

Any_Source_Errors: dict[str, str | None] = {
    "Could not establish session to SSH gateway": None,
    # Raised by `_check_direct_host` when a direct (untunneled) database connection's host doesn't
    # resolve, or resolves to a private/internal address. Mirrors the `SSH tunnel host not allowed`
    # entry: a config problem only the customer can fix, so retrying just re-hits the same
    # rejection. Match the stable prefix and exclude the volatile host details that follow it.
    DATABASE_HOST_NOT_ALLOWED_ERROR: DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    # Raised by the shared HTTP adapter when a request targets an out-of-band interaction domain.
    # The host is in the source's config, so every retry replays the same refusal.
    SOURCE_HOST_NOT_ALLOWED_ERROR: (
        "PostHog rejected this source's host because it belongs to a blocked domain. "
        "Point the source at a host on a domain you control, then re-enable the sync."
    ),
    # Raised by `_pinned_ssh_host` for the bastion, the same class of config problem as the entry
    # above: the tunnel host doesn't resolve, or resolves to a private/internal address.
    SSH_TUNNEL_HOST_NOT_ALLOWED_ERROR: (
        "PostHog rejected this source's SSH tunnel host because it either couldn't be resolved, or "
        "resolves to a private/internal address. Check the tunnel host is spelled correctly and "
        "reachable from the public internet, then re-enable the sync."
    ),
    # Raised by `SSHTunnel.get_tunnel` when `is_auth_valid()` fails — the SSH tunnel private key
    # can't be parsed, or password auth is missing a username/password. Shared by every
    # SSH-capable source (Postgres, Redshift, MySQL, MSSQL, ClickHouse). The auth config is fixed,
    # so retrying just replays the same invalid credentials; stop and tell the customer to fix it.
    "SSHTunnel auth is not valid": (
        "Your SSH tunnel credentials are not valid. Check the SSH authentication details "
        "(private key, passphrase, or username and password) on the source's SSH tunnel "
        "configuration, then re-enable the sync."
    ),
    MISSING_PRIMARY_KEYS_ERROR: MISSING_PRIMARY_KEY_DISABLED_MESSAGE,
    UNSUPPORTED_SYNC_TYPE_ERROR: UNSUPPORTED_SYNC_TYPE_DISABLED_MESSAGE,
    DUPLICATE_PRIMARY_KEYS_ERROR: DUPLICATE_PRIMARY_KEY_DISABLED_MESSAGE,
    "Integration matching query does not exist": MISSING_INTEGRATION_MESSAGE,
    # `OAuthMixin.get_oauth_integration` catches `Integration.DoesNotExist` and re-raises these
    # two, so the ORM wording above never reaches here for the sources that go through it. Left
    # unclassified they were retried to exhaustion and then shown raw, echoing an internal
    # integration id back at the customer.
    "Integration not found:": MISSING_INTEGRATION_MESSAGE,
    "Missing integration ID": MISSING_INTEGRATION_MESSAGE,
    # Raised by `SourceInputsStore.load` when a source has no copy of its connection fields in `job_inputs` and
    # its credentials row is missing or unreadable. A retry reads the same row, so only new credentials help.
    SOURCE_CREDENTIALS_MISSING_ERROR: (
        "The saved credentials of this source are missing or cannot be read. Enter the credentials of the "
        "source again, or reconnect its account, then re-enable the sync."
    ),
    # A fatal TLS alert from the remote host (raised in the shared HTTP transport for every
    # REST-based source). The server refused the handshake, which is deterministic for a given
    # host/TLS config — retrying replays the identical failure, so it's not transient. Usually a
    # misconfigured or wrong host/URL on the customer's side. Match the stable alert name, not the
    # volatile `_ssl.c:NNNN` suffix or per-request host.
    "SSLV3_ALERT_HANDSHAKE_FAILURE": "Could not complete a secure (TLS) connection to the source's server — the handshake was rejected. Please check the configured host/URL is correct and that the server supports a compatible TLS version.",
    # Raised by `get_incremental_field_value` when the configured incremental field isn't a column
    # in the extracted rows (e.g. a display label persisted instead of the real field name). The
    # config is wrong, so every retry replays the same failure — pause and tell the user to fix it.
    "was not found in the data returned by the source": (
        "The incremental field configured for this table doesn't exist in the data the source returns. "
        "Edit the table's sync method, pick a valid incremental field, then re-enable the sync."
    ),
    # Raised by the pipeline when a column's incoming values no longer fit the stored Delta column
    # type — the source column was widened (e.g. Postgres `integer` → `bigint`) or now carries larger
    # decimals than the stored type can hold. delta-rs can't widen a column in place, so every retry
    # replays the same failure. Already non-retryable for SQL sources; declare it here so REST and
    # managed sources stop retrying too.
    "Source column type changed": (
        "A column's type changed in your source and no longer fits the type we stored. We can't widen "
        "an existing column in place — please reset and fully re-sync this table to adopt the new type."
    ),
    # Raised in shared pipeline code (`table_from_py_list` → `_process_batch`) when a column imported
    # as a number contains non-numeric text. The same cells fail identically on every retry regardless
    # of source. Already non-retryable for Google Sheets via its own get_non_retryable_errors; declare
    # it here so every other source stops retrying too. The enriched message names the offending column
    # and shows example cells, so keep the raw error rather than replacing it with a generic one.
    "must be real number, not str": None,
    # Raised before extraction, and again before the table changes, when a migration source must not
    # adopt a self-managed table because the access rules changed. Only a person can fix the rules,
    # and the message names the table and the next step, so keep it.
    ADOPTION_ACCESS_ERROR: None,
    # Raised by botocore (`is_valid_endpoint_url`) when the object storage endpoint URL has a
    # hostname it rejects — most often an underscore, invalid in a DNS hostname but common in a
    # self-hosted deployment's OBJECT_STORAGE_ENDPOINT (e.g. a docker service name). The endpoint is
    # fixed for the deployment, so every retry replays the identical ValueError. Batch exports already
    # classifies this the same way (InvalidS3EndpointError). Match the stable "Invalid endpoint:"
    # prefix, not the URL itself, which can carry deployment host detail.
    "Invalid endpoint: ": (
        "The object storage endpoint URL isn't valid. Its hostname contains characters that S3 "
        "clients reject, such as an underscore. Fix the endpoint URL in your object storage settings, "
        "then re-enable the sync."
    ),
    # Raised in shared pipeline code (`table_from_py_list` → `_process_batch`) when a batch carries
    # rows that aren't objects, such as a REST resource whose selected response field holds arrays or
    # scalars. Keyless rows carry no column names to build a table from, and the same shape comes back
    # on every retry. Keep in step with `NON_MAPPING_ROW_ERROR` in arrow_utils.
    "Rows from this table are not JSON objects": (
        "This table's rows aren't objects with named fields, so PostHog has no columns to import. "
        "If the source lets you choose which part of the response to read, point it at a list of "
        "objects, then re-enable the sync."
    ),
}


# Customer-facing copy for a failure that stayed retryable and still exhausted its retry budget.
# Nothing is disabled and the schema syncs again on its next schedule, so the copy explains that
# rather than asking for a re-enable.
TRANSIENT_SOURCE_CONNECTION_MESSAGE = (
    "PostHog lost its connection to your source and couldn't reconnect. Check that it stays "
    "reachable and doesn't drop idle connections; the next sync runs on schedule."
)

# libpq prefixes a failure with "connection to server at <host>, port <port> failed:" only while it
# sets the connection up. A drop there never reached an idle connection, so the generic copy points
# the customer at the wrong cause. A server that accepts the TCP connection and then closes it
# during startup is usually down, or an allowlist in front of it rejects PostHog's addresses.
LIBPQ_CONNECT_FAILURE_MARKER = "connection to server at"

TRANSIENT_CONNECT_DROPPED_MESSAGE = (
    "Your database closed the connection while PostHog was connecting. Check that it's running and "
    "allows PostHog's IP addresses; the next sync runs on schedule."
)

# A tunneled source connects to the local end of the SSH tunnel, which `SSHTunnel.get_tunnel` binds
# to loopback, so libpq names that address instead of the customer's host. The local end accepts the
# connection and closes it when the SSH server cannot reach the database behind it, so an IP
# allowlist is not the cause. Wording mirrors `_SSH_FORWARD_FAILED_GUIDANCE` in the Postgres source.
LIBPQ_SSH_TUNNEL_CONNECT_FAILURE_MARKER = f'{LIBPQ_CONNECT_FAILURE_MARKER} "127.0.0.1"'

TRANSIENT_SSH_TUNNEL_CONNECT_DROPPED_MESSAGE = (
    "Your SSH server couldn't reach your database through the tunnel. Check the database host and "
    "port set for the tunnel; the next sync runs on schedule."
)

# The SSH server refused a share of the connections that the tables of one source opened at the
# same time. The schema stays enabled, so the copy names the server setting that sets the limit.
TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE = (
    "Your SSH server closed PostHog's connection before the SSH handshake. SSH servers do this when "
    "too many new connections arrive at the same time, and PostHog opens one for each table it "
    "syncs. This sync is still enabled and will run again on its next schedule. If this keeps "
    "happening, raise MaxStartups in the SSH server's sshd_config, and check that the server allows "
    "PostHog's IP addresses."
)

# Shown once the server closed before its banner on every run of a full failure streak. A busy server
# refuses only part of a burst, so that many in a row points at a wrong port or a blocked address.
SSH_GATEWAY_KEPT_CLOSING_MESSAGE = (
    "Your SSH server closed PostHog's connection before the SSH handshake on several syncs in a row. "
    "Check that the SSH host and port point to an SSH server, not the database port, and that the "
    "server allows PostHog's IP addresses, then re-enable the sync."
)

TRANSIENT_POOLER_MESSAGE = (
    "Your database's connection pooler couldn't reach your database and refused the connection. "
    "Check that the database is running; the next sync runs on schedule."
)

TRANSIENT_EGRESS_MESSAGE = (
    "PostHog couldn't reach your source over the network. This is on PostHog's side and usually "
    "clears on its own; the next sync runs on schedule."
)

# Copy for a table the running worker has no schema for. The web pods and the workers deploy
# separately, so a newly shipped table is selectable before every worker can sync it.
NEW_TABLE_NOT_READY_MESSAGE = (
    "This table was added to PostHog too recently for this sync to pick it up. Nothing is wrong "
    "with your source; the next sync runs on schedule."
)

TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE = (
    "Your source's API was temporarily unavailable, so this sync couldn't finish. The next sync runs on schedule."
)

# The import activity ran past its start-to-close (or schedule-to-close) budget. Those budgets are
# a day for a full refresh and a week for an incremental run, so reaching one means the extraction
# itself cannot finish in the window rather than that something stalled.
SYNC_RUN_TOO_LONG_MESSAGE = (
    "This sync ran longer than PostHog allows and stopped before it finished. Switch this table to "
    "incremental sync, or sync less data, so the next run finishes in time."
)

# An activity that stopped heartbeating, that no worker picked up in time, or a bookkeeping activity
# (job creation, billing check) that ran past its one-minute budget. All are PostHog-side and clear
# on their own, so the copy asks nothing of the customer.
SYNC_RUN_STALLED_MESSAGE = (
    "This sync stopped making progress on PostHog's side and did not finish. The next sync runs on schedule."
)

# A retryable failure that outlives its retries keeps whatever the driver said, so `latest_error`
# ends up holding raw connection text — a psycopg "connection to server at <host>, port <port>
# failed: ..." line, a pymysql `(2013, ...)` tuple, a urllib3 connection-pool dump. None of it
# names something the customer can act on, and all of it echoes their host and port back at them.
# Unlike `Any_Source_Errors` above, matching here only rewrites the stored message: the error stays
# retryable and the schema stays enabled. Keys are the same stable, host-free fragments the sources
# already classify these conditions by, so they can't collide with a customer value.
# A source reached over Railway's TCP proxy. A driver names the endpoint it dialled in the
# connection-drop message, as the host it resolved and the address behind it, so the proxy is
# identifiable from the error text without reading the source config. Both markers belong to the
# TCP proxy alone: `.rlwy.net` is the domain it hands out, and `66.33.22.0/24` is the address range
# it resolved to as of October 2026, matched because customers paste the address as often as the
# host name. A Railway-hosted HTTP API is `*.up.railway.app` and matches neither, so a REST source
# behind one keeps the copy for its own failure.
RAILWAY_PROXY_ENDPOINT_MARKERS = (".rlwy.net", "66.33.22.")


# Specialises TRANSIENT_SOURCE_CONNECTION_MESSAGE for that proxy. The generic copy asks the customer
# to look for a pooler, a firewall or an SSH tunnel ending the connection, and on Railway the thing
# in front of the source is none of those, so it sends them looking for something they cannot find.
RAILWAY_PROXY_CONNECTION_MESSAGE = (
    "PostHog's connection to your source kept closing before the sync could finish. This host is "
    "Railway's TCP proxy, which closes connections when the service behind it is asleep or out of "
    "connection slots. In Railway, check that the service is running, and check its connection "
    "limit. This sync is still enabled and will run again on its next schedule."
)


Transient_Error_Messages: dict[str, str] = {
    # Before the generic connection-drop copy below, because first match wins and this one names
    # the cause. Railway's own host strings, which libpq prints in the connection-drop message.
    **dict.fromkeys(RAILWAY_PROXY_ENDPOINT_MARKERS, RAILWAY_PROXY_CONNECTION_MESSAGE),
    # libpq/psycopg losing an established connection, at connect or mid-stream, in every wording
    # `_CONNECTION_DROPPED_ERROR_SUBSTRINGS` (postgres.py) retries in-process first.
    "server closed the connection unexpectedly": TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    "SSL connection has been closed unexpectedly": TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    "SSL SYSCALL error": TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    "connection to server was lost": TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    # pymysql error 2013, retried in-process by `_connect_with_transient_retry` (mysql.py). The
    # deterministic filesort variant carries its own marker and is classified non-retryable first.
    "Lost connection to MySQL server": TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    # A TLS session cut at the socket, which clickhouse-connect surfaces through urllib3 rather
    # than as a driver error (see the ClickHouse source's `get_retryable_errors`).
    "UNEXPECTED_EOF_WHILE_READING": TRANSIENT_SOURCE_CONNECTION_MESSAGE,
    # Supavisor refusing a connect because its own lookup of the tenant's database failed — the
    # pooler's bookkeeping, not the customer's credentials, which postgres.py retries in-process.
    "(ECIRCUITBREAKER) failed to retrieve database credentials": TRANSIENT_POOLER_MESSAGE,
    "(EAUTHQUERY)": TRANSIENT_POOLER_MESSAGE,
    # PostHog's own egress proxy refusing the CONNECT. Nothing on the customer's side is wrong, so
    # this message asks nothing of them.
    "Cannot connect to proxy": TRANSIENT_EGRESS_MESSAGE,
    **dict.fromkeys(TRANSIENT_EGRESS_PROXY_ERRORS, TRANSIENT_EGRESS_MESSAGE),
    # A vendor API that was down or overloaded, in the wording `requests.raise_for_status()` builds:
    # "<status> Server Error: <reason> for url: <url>". REST sources retry these in their transport
    # and again through Temporal, so reaching here means the outage outlasted both and the stored
    # text is a bare status plus the vendor URL. Only the gateway statuses are mapped: a 500 can be
    # one request the vendor mishandles every time, which is not an outage that clears on its own.
    # The host policy's own lookup never answered. Every SQL source reaches it through the shared
    # tunnel layer, so it is mapped here rather than per source.
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR: TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE,
    TEMPORARY_HOST_RESOLUTION_PREFIX: (
        "PostHog couldn't resolve your source's host: the lookup kept failing without an answer. "
        "Check that the host name is correct and that its DNS records are answering; the next sync "
        "runs on schedule."
    ),
    UNKNOWN_RESOURCE_PREFIX: NEW_TABLE_NOT_READY_MESSAGE,
    "502 Server Error": TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE,
    "503 Server Error": TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE,
    "504 Server Error": TRANSIENT_VENDOR_UNAVAILABLE_MESSAGE,
    # Mixpanel signals a server-side abort inside an already-committed 200 body, so the export
    # stops part-way through a day (mixpanel.py `EXPORT_TRUNCATED_ERROR`). The day is re-fetched
    # in-process first; this copy is what the customer reads once those retries run out.
    "Mixpanel export: stream ended early": (
        "Mixpanel stopped sending a day of events before the export finished. This is on "
        "Mixpanel's side and usually clears on its own; the next sync runs on schedule."
    ),
}


UNEXPECTED_ERROR_MESSAGE = "An unexpected error has occurred"

CANCELLED_RUN_MESSAGE = (
    "This sync run was cancelled before it finished. This usually happens when a newer run replaces "
    "it or the source is paused. It will run again on its next schedule."
)

TRANSIENT_SOURCE_ERROR_MESSAGE = (
    "The source's API kept returning temporary errors, such as rate limits or server errors, so this "
    "sync run did not finish. This is usually a short problem on the source's side. The sync will run "
    "again on its next schedule."
)

# The marker hand-rolled source transports raise once their own backoff on a 429 or 5xx runs out:
# "<Vendor> API error (retryable): status=<code>, url=<url>". Unlike `RESTClientRetryableError`
# it reaches the finalizer as plain message text, which carries the vendor URL and, for a
# self-hosted source, the customer's own host.
RETRYABLE_STATUS_ERROR_MARKER = "(retryable): status="


IMPORT_ACTIVITY_TYPE = import_data_activity_sync.__name__


def _failure_type(cause: BaseException) -> str | None:
    """The class name of the exception a run failed with, read the same way for both runtimes.

    Temporal converts an exception that leaves an activity into an `ApplicationError` whose `type`
    is the original class name. A run outside an activity raises the original exception, so its
    class name is the same value. Other Temporal failures (a cancel, a timeout) have no such type.
    """
    if isinstance(cause, exceptions.ApplicationError):
        return cause.type
    if isinstance(cause, exceptions.FailureError):
        return None
    return type(cause).__name__


def _render_failure(cause: BaseException | None) -> str:
    """`internal_error` text in the form Temporal gives an `ApplicationError`: `<Class>: <message>`.

    `_is_app_db_failure` reads the class name from that prefix, so a plain exception must carry it too.
    """
    if cause is None or isinstance(cause, exceptions.FailureError):
        return str(cause)
    return f"{type(cause).__name__}: {cause}"


def _customer_facing_error(cause: BaseException | None, activity_type: str | None = None) -> str:
    """`latest_error` text a customer reads, without the leaked internal exception class name.

    Temporal renders a wrapped activity failure as ``<ExceptionClass>: <message>`` (see
    `ApplicationError.__str__`), so ``str(cause)`` prefixes the customer-facing error with an
    internal Python class name that means nothing to them: ``RESTClientRetryableError`` for a
    REST source that exhausted its retries on an HTTP 429/5xx, ``NonReportableError`` for a
    retryable connection drop, or a raw driver ``OperationalError``. The wrapped ``message``
    carries the same detail without that prefix. This only affects errors we don't rewrite via
    the non-retryable map below (retryable exhaustion and unclassified failures); ``internal_error``
    still records the full ``str(cause)`` for debugging.
    """
    # A wrapped ActivityError can carry no cause; `str(None)` would show the customer "None".
    if cause is None:
        return UNEXPECTED_ERROR_MESSAGE
    # A cancelled activity surfaces as a Temporal `CancelledError` whose `message` is the bare word
    # "Cancelled" — meaningless to a customer, and not a failure they caused (a newer run superseded
    # this one, the source was paused, or a worker was rolled). Give them something readable.
    if isinstance(cause, exceptions.CancelledError):
        return CANCELLED_RUN_MESSAGE
    # A REST source exhausted every retry on a transient upstream failure (an HTTP 429/5xx, a dropped
    # connection, or a timeout). Temporal records it as an ApplicationError typed
    # `RESTClientRetryableError` (or `RetryableHTTPError` for a source on `vendor_retry`), whose
    # message is a raw string like "HTTP 503 for <url>". That status
    # code means nothing to a customer, so replace it with a message that names the cause and says the
    # sync retries on its next schedule.
    if _failure_type(cause) in (RESTClientRetryableError.__name__, RetryableHTTPError.__name__):
        return TRANSIENT_SOURCE_ERROR_MESSAGE
    # A timed-out activity carries Temporal's own wording for its message ("activity StartToClose
    # timeout"), which names our orchestration rather than anything the customer can act on. Only the
    # import activity's run budget means the customer has too much data per run. Every other activity
    # has a budget of minutes, so running past it is a slow step on our side that recovers by itself.
    if isinstance(cause, exceptions.TimeoutError):
        if (
            cause.type in (TimeoutType.START_TO_CLOSE, TimeoutType.SCHEDULE_TO_CLOSE)
            and activity_type == IMPORT_ACTIVITY_TYPE
        ):
            return SYNC_RUN_TOO_LONG_MESSAGE
        return SYNC_RUN_STALLED_MESSAGE
    message = getattr(cause, "message", None)
    return message or str(cause)


def _is_app_db_failure(internal_error: str) -> bool:
    """Whether a run failed against PostHog's own app DB rather than the customer's source.

    Temporal renders a wrapped activity failure as ``<ExceptionClass>: <message>`` (see
    ``ApplicationError.__str__``), so the class the activity failed with survives into
    ``internal_error``. ``django.db.InternalError`` is our own ORM: a source reaches a customer
    database over a raw driver connection, whose read-only error is psycopg's
    ``ReadOnlySqlTransaction`` and renders under that name instead. The two carry the same message,
    which is why the class name has to do the telling.

    The phrase narrows the class, mirroring ``is_stale_connection_read_only_error``: Django reports
    corrupted data and failed-transaction states under the same class, and those are defects rather
    than an outage that clears on its own.
    """
    normalized = internal_error.lower()
    return normalized.startswith(APP_DB_ERROR_PREFIX) and READ_ONLY_TRANSACTION_PHRASE in normalized


def _non_retryable_error_message(non_retryable_errors: dict[str, str | None], internal_error: str) -> str | None:
    """Customer-facing copy for a non-retryable failure: the first matching entry that has one.

    A `None` entry only marks the error non-retryable. Temporal prefixes the driver's class name, so
    a class-name key such as `InsufficientPrivilege` matches the same error as a later key that
    carries the message, and it must not hide that message.
    """
    return next(
        (
            message
            for pattern, message in non_retryable_errors.items()
            if message is not None and error_message_matches(internal_error, [pattern])
        ),
        None,
    )


def _transient_error_message(internal_error: str) -> str | None:
    """Customer-facing copy for a transient failure that outlived its retries, if we have any.

    First match wins, mirroring how the non-retryable path picks its friendly message.
    """
    message = next(
        (
            message
            for pattern, message in Transient_Error_Messages.items()
            if error_message_matches(internal_error, [pattern])
        ),
        None,
    )
    if message == TRANSIENT_SOURCE_CONNECTION_MESSAGE and error_message_matches(
        internal_error, [LIBPQ_CONNECT_FAILURE_MARKER]
    ):
        if error_message_matches(internal_error, [LIBPQ_SSH_TUNNEL_CONNECT_FAILURE_MARKER]):
            return TRANSIENT_SSH_TUNNEL_CONNECT_DROPPED_MESSAGE
        return TRANSIENT_CONNECT_DROPPED_MESSAGE
    return message


def _ssh_gateway_kept_closing(schema_id: str, team_id: int, job_id: str) -> bool:
    """Whether the runs before this one also ended with the server closing before its banner.

    The close is retryable because a busy server refuses only part of a burst. A wrong port or a
    server that blocks PostHog closes on every run, so a full failure streak of it disables the schema.
    """
    earlier_runs = GIVE_UP_AFTER_FAILED_RUNS - 1
    earlier_errors = list(
        ExternalDataJob.objects.filter(schema_id=schema_id, team_id=team_id)
        .exclude(id=job_id)
        .order_by("-created_at")
        .values_list("latest_error", flat=True)[:earlier_runs]
    )
    return len(earlier_errors) == earlier_runs and all(
        error == TRANSIENT_SSH_GATEWAY_BUSY_MESSAGE for error in earlier_errors
    )


def _fail_stale_running_schema(
    schema_id: str, team_id: int, latest_error: str | None, logger: FilteringBoundLogger
) -> None:
    """Repaint a schema stuck on Running when a run failed without leaving a job to finalize.

    Mirrors `update_external_job_status`: CDC halted markers absorb status updates, so a halted
    schema is left alone.
    """
    schema = ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id).first()
    if schema is None or schema.status != ExternalDataSchema.Status.RUNNING or schema.cdc_halted:
        return
    schema.status = ExternalDataSchema.Status.FAILED
    # latest_error is raw driver/vendor text and can carry a NUL byte, which Postgres text
    # columns reject outright.
    schema.latest_error = strip_null_bytes(latest_error)
    schema.save(update_fields=["status", "latest_error", "updated_at"])
    logger.info("Reset stale Running schema status to Failed", schema_id=schema_id)


# The workflow fills this in as a run unwinds — status, then the error fields on the failure
# paths — so it is mutated after construction by design.
@dataclasses.dataclass(frozen=False)
class UpdateExternalDataJobStatusInputs:
    team_id: int
    job_id: str | None
    schema_id: str
    source_id: str
    status: str
    internal_error: str | None
    latest_error: str | None
    # Run id stamped on the job row by the create-job activity, so finalization can resolve this
    # run's own job when job_id never made it back. Optional for mixed-version workers mid-rollout.
    workflow_run_id: str | None = None
    release_lock_token: str | None = None

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "team_id": self.team_id,
            "job_id": self.job_id,
            "schema_id": self.schema_id,
            "source_id": self.source_id,
            "status": self.status,
            "workflow_run_id": self.workflow_run_id,
        }


class FailureKind(enum.Enum):
    WORKER_SHUTDOWN = "worker_shutdown"
    BILLING_LIMIT_TOO_LOW = "billing_limit_too_low"
    NON_RETRYABLE = "non_retryable"
    OTHER = "other"


@frozen
class FailureOutcome:
    kind: FailureKind
    # None keeps the value the finalizer inputs already hold.
    status: str | None
    internal_error: str | None
    latest_error: str | None

    @property
    def should_reraise(self) -> bool:
        return self.kind in (FailureKind.NON_RETRYABLE, FailureKind.OTHER)

    def apply_to(self, update_inputs: UpdateExternalDataJobStatusInputs) -> None:
        if self.status is not None:
            update_inputs.status = self.status
        if self.internal_error is not None:
            update_inputs.internal_error = self.internal_error
        if self.latest_error is not None:
            update_inputs.latest_error = self.latest_error


def classify_failure(cause: BaseException | None, *, is_v3: bool, activity_type: str | None = None) -> FailureOutcome:
    """How the finalizer records a run that failed with `cause`.

    `cause` is the `ApplicationError` of a failed import activity, or the plain exception of a run
    outside an activity. `activity_type` names the activity that failed, and is None outside one.
    The workflow calls this, so it must stay pure: no I/O and no clock.
    """
    failure_type = _failure_type(cause) if cause is not None else None
    if failure_type == "WorkerShuttingDownError":
        if not is_v3:
            return FailureOutcome(kind=FailureKind.WORKER_SHUTDOWN, status=None, internal_error=None, latest_error=None)
        # No final batch reached the queue, so the loader can never complete this job.
        # A COMPLETED write would release the pipeline lock and let the buffered run
        # extract the same table again on top of this run's still-queued batches.
        return FailureOutcome(
            kind=FailureKind.WORKER_SHUTDOWN,
            status=ExternalDataJob.Status.FAILED,
            internal_error=_render_failure(cause),
            latest_error=WORKER_RESTART_ERROR_MESSAGE,
        )
    if failure_type == "BillingLimitsWillBeReachedException":
        return FailureOutcome(
            kind=FailureKind.BILLING_LIMIT_TOO_LOW,
            status=ExternalDataJob.Status.BILLING_LIMIT_TOO_LOW,
            internal_error=None,
            latest_error=None,
        )
    if failure_type == "NonRetryableException":
        assert cause is not None
        wrapped = cause.__cause__
        # `_customer_facing_error` here too (like the fallback below): a non-retryable error whose
        # friendly mapping is None keeps its raw message, and the finalization activity won't
        # overwrite it — so the rendered wrapped error would leak the exception class name.
        return FailureOutcome(
            kind=FailureKind.NON_RETRYABLE,
            status=ExternalDataJob.Status.FAILED,
            internal_error=_render_failure(wrapped),
            latest_error=_customer_facing_error(wrapped, activity_type),
        )
    return FailureOutcome(
        kind=FailureKind.OTHER,
        status=ExternalDataJob.Status.FAILED,
        internal_error=_render_failure(cause),
        latest_error=_customer_facing_error(cause, activity_type),
    )


@activity.defn
async def update_external_data_job_model(inputs: UpdateExternalDataJobStatusInputs) -> None:
    bind_contextvars(team_id=inputs.team_id)
    logger = LOGGER.bind()

    await _update_job_status(inputs, logger, exclude_workflow_id=activity.info().workflow_id)

    # After the status write, as the separate release activity ran, and only when it returned:
    # a status write that raises leaves the lock to its holder, as before. The release itself
    # never raises (see release_v3_pipeline_lock), matching the swallowed failure of that activity.
    if inputs.release_lock_token:
        released = await asyncio.to_thread(
            release_v3_pipeline_lock, inputs.team_id, inputs.schema_id, inputs.release_lock_token
        )
        logger.info("Released V3 pipeline lock after finalization", released=released)


async def _update_job_status(
    inputs: UpdateExternalDataJobStatusInputs, logger: FilteringBoundLogger, *, exclude_workflow_id: str | None
) -> None:
    """Write the run's final status. `exclude_workflow_id` names the run that is finishing, so an
    automatic disable does not cancel it."""
    rows_tracked = await get_rows(inputs.team_id, inputs.schema_id)
    if rows_tracked > 0 and inputs.status == ExternalDataJob.Status.COMPLETED:
        # `rows_tracked` is decremented by rows actually written, but incremented by
        # `resource.rows_to_sync`, a pre-extraction COUNT(*) probe (see e.g. `_get_rows_to_sync`)
        # that can race with concurrent changes on a live source table. A small positive leftover
        # here is an expected consequence of that estimate rather than a pipeline bug, so log it
        # instead of capture_exception; finish_row_tracking below clears the key regardless.
        logger.warning(f"Rows tracked is greater than 0 on a COMPLETED job. rows_tracked={rows_tracked}")

    await finish_row_tracking(inputs.team_id, inputs.schema_id)

    if inputs.job_id is None:

        def _resolve_job() -> ExternalDataJob | None:
            # Resolve this run's own job by run id; the finally-block update is the only finalizer for
            # zero-batch runs (e.g. quiet Slack channels) that never send a batch to complete the job.
            # The create-job activity stamps the run id on every row it inserts, so a miss means this run
            # never created a job. The legacy fallback would then pick an unrelated RUNNING job, such as
            # an orphan from an earlier run, and fail it with this run's error.
            if inputs.workflow_run_id is not None:
                return (
                    ExternalDataJob.objects.filter(team_id=inputs.team_id, workflow_run_id=inputs.workflow_run_id)
                    .order_by("-created_at")
                    .first()
                )
            # Legacy fallback for runs started before workflow_run_id existed; racy under concurrent runs.
            return (
                ExternalDataJob.objects.filter(schema_id=inputs.schema_id, status=ExternalDataJob.Status.RUNNING)
                .order_by("-created_at")
                .first()
            )

        job: ExternalDataJob | None = await database_sync_to_async_pool(_resolve_job)()
        if job is None:
            # A FAILED finalization with no resolvable job means an early activity (e.g. create-job)
            # failed before a row was committed. That failure is already reported on its own, so
            # don't double-alarm. But the schema may have been painted Running by whatever triggered
            # this run, and with no job there is no later finalization to repaint it, so reset it
            # here or it stays stuck on Running forever. A non-FAILED finalization that can't find
            # its job is a real anomaly (work we think succeeded has nowhere to record it): surface it.
            logger.warning("No job to update status on", workflow_run_id=inputs.workflow_run_id)
            if inputs.status == ExternalDataJob.Status.FAILED:
                await database_sync_to_async_pool(_fail_stale_running_schema)(
                    inputs.schema_id, inputs.team_id, inputs.latest_error, logger
                )
            else:
                capture_exception(Exception("Data import finalization could not resolve a job to update"))
            return

        job_id = str(job.pk)
    else:
        job_id = inputs.job_id

    source: ExternalDataSource | None = None
    has_non_retryable_error = False
    platform_failure = inputs.latest_error == SYNC_RUN_STALLED_MESSAGE
    if inputs.internal_error:
        logger.exception(
            f"External data job failed for external data schema {inputs.schema_id} on job {inputs.job_id} with error: {inputs.internal_error}"
        )

        internal_error_normalized = re.sub("[\n\r\t]", " ", inputs.internal_error)

        source = await database_sync_to_async_pool(ExternalDataSource.objects.get)(pk=inputs.source_id)
        source_cls = SourceRegistry.get_source(source.source_type)
        non_retryable_errors = source_cls.get_non_retryable_errors()

        if len(non_retryable_errors) == 0:
            non_retryable_errors = Any_Source_Errors
        else:
            non_retryable_errors = {**Any_Source_Errors, **non_retryable_errors}

        # A failure against our own app DB carries the same text as several source-side conditions
        # (SQLSTATE 25006 after a failover, our pooler's "server login has been failing"), so
        # matching it here would disable a sync whose source never failed, and hand the customer a
        # message telling them to go fix a database that is working.
        # The same applies to an error from our own warehouse bucket: its 403 body says "not
        # authorized", which source maps read as a customer access denial.
        if _is_app_db_failure(internal_error_normalized):
            platform_failure = True
            inputs.latest_error = POSTHOG_DATABASE_UNAVAILABLE_MESSAGE
        elif is_warehouse_bucket_error(internal_error_normalized):
            platform_failure = True
            inputs.latest_error = OBJECT_STORE_TRANSIENT_MESSAGE

        has_non_retryable_error = not platform_failure and error_message_matches(
            internal_error_normalized, non_retryable_errors.keys()
        )
        if (
            not has_non_retryable_error
            and not platform_failure
            and error_message_matches(internal_error_normalized, [SSH_GATEWAY_CLOSED_BEFORE_BANNER_ERROR])
            and await database_sync_to_async_pool(_ssh_gateway_kept_closing)(inputs.schema_id, inputs.team_id, job_id)
        ):
            has_non_retryable_error = True
            inputs.latest_error = SSH_GATEWAY_KEPT_CLOSING_MESSAGE

        if has_non_retryable_error:
            friendly_error = _non_retryable_error_message(non_retryable_errors, internal_error_normalized)
            if friendly_error is not None:
                logger.exception(friendly_error)
                inputs.latest_error = friendly_error

            # Computed after the friendly error so the teardown records the same message
            # the job will show. Excluding this workflow keeps the disable's teardown from
            # cancelling the very run that is already finishing through its failure path.
            await database_sync_to_async_pool(update_should_sync)(
                schema_id=inputs.schema_id,
                team_id=inputs.team_id,
                should_sync=False,
                disable_error_message=inputs.latest_error or AUTO_DISABLED_JOB_ERROR,
                disable_exclude_workflow_id=exclude_workflow_id,
            )
        elif not platform_failure:
            # A retryable failure that outlasted the whole retry budget lands here with
            # `latest_error` still set to the raw driver text. The generic transient copy is
            # consulted first; the source's own exhaustion messages cover the classes it does not
            # name. Retryability is untouched: the schema is not disabled and the next scheduled
            # run still tries.
            # The retryable-status marker comes last, so a source that names its own vendor in
            # `get_retry_exhausted_errors` keeps that copy.
            transient_message = (
                _transient_error_message(internal_error_normalized)
                or next(
                    (
                        message
                        for error, message in source_cls.get_retry_exhausted_errors().items()
                        if error_message_matches(internal_error_normalized, [error])
                    ),
                    None,
                )
                or (
                    TRANSIENT_SOURCE_ERROR_MESSAGE
                    if error_message_matches(internal_error_normalized, [RETRYABLE_STATUS_ERROR_MARKER])
                    else None
                )
            )
            if transient_message is not None:
                inputs.latest_error = transient_message

    # A failure PostHog caused says nothing about the source, and an auto-disabled schema runs
    # again only once a person turns syncing back on, so neither may throttle the next run.
    counts_as_source_failure = (
        not platform_failure
        and not has_non_retryable_error
        and (inputs.latest_error not in (WORKER_RESTART_ERROR_MESSAGE, CANCELLED_RUN_MESSAGE))
    )

    await database_sync_to_async_pool(update_external_job_status)(
        job_id=job_id,
        status=ExternalDataJob.Status(inputs.status),
        latest_error=inputs.latest_error,
        logger=logger,
        team_id=inputs.team_id,
        counts_as_source_failure=counts_as_source_failure,
    )

    if inputs.internal_error and source is not None:
        # This activity runs once the workflow has given up, so every error reaching here has
        # already exhausted its retries — including the ones no source classified. Those used to
        # leave a schema in error state with no event behind it, which is why whole classes of
        # failure only ever surfaced through support tickets. Emit for both outcomes and
        # distinguish them with a property. The capture comes after the DB writes because this
        # activity retries without limit: emitting first would duplicate the event on every
        # attempt a transient DB failure causes. The error text is uncurated exception output,
        # so cap what flows into analytics.
        posthoganalytics.capture(
            distinct_id=get_machine_id(),
            event="schema non-retryable error" if has_non_retryable_error else "schema unclassified error",
            properties={
                "schemaId": inputs.schema_id,
                "sourceId": inputs.source_id,
                "sourceType": source.source_type,
                "jobId": inputs.job_id,
                "teamId": inputs.team_id,
                "error": inputs.internal_error[:1000],
                "classified": has_non_retryable_error,
            },
        )

    if inputs.status == ExternalDataJob.Status.COMPLETED:
        # The status write above already committed, so nothing here may fail the finalization —
        # not the read back, not the classification. A job we cannot bill for is worth less than
        # a sync that has to run again.
        try:
            # Read the job back rather than trusting `inputs`: the status write is absorbing, so
            # it can leave a job that stayed FAILED, and the row counter is written elsewhere.
            completed_job = await database_sync_to_async_pool(
                ExternalDataJob.objects.select_related("pipeline").filter(team_id=inputs.team_id, id=job_id).first
            )()
            billed = billed_usage_for_job(completed_job) if completed_job else None
            if completed_job and billed:
                usage_key, rows = billed
                await areport_usage(
                    [
                        UsageRecord(
                            record_id=str(completed_job.id),
                            producer_id="warehouse-sources",
                            team_id=completed_job.team_id,
                            usage_key=usage_key,
                            unit="rows",
                            quantity=rows,
                        )
                    ],
                    site="warehouse_rows",
                )
        except Exception:
            logger.exception(f"Could not collect usage for external data job {job_id}")

    logger.info(
        f"Updated external data job with for external data source {job_id} to status {inputs.status}",
    )

    # If an admin action paused the schedule before triggering this run, auto-
    # unpause it on COMPLETED so support ops don't have to remember. On any
    # non-COMPLETED outcome (FAILED, BILLING_LIMIT_REACHED, …) the flag stays
    # set and the schedule stays paused — a human looks at it before resuming.
    if inputs.status == ExternalDataJob.Status.COMPLETED:
        try:
            if await database_sync_to_async_pool(resume_schedule_after_ad_hoc_run)(
                inputs.schema_id, inputs.team_id, job_id
            ):
                logger.info(
                    f"Auto-unpaused schedule for schema {inputs.schema_id} after successful admin-triggered run"
                )
        except Exception:
            logger.exception(f"Failed to auto-unpause schedule for schema {inputs.schema_id} after admin run")


@dataclasses.dataclass
class CreateSourceTemplateInputs:
    team_id: int
    run_id: str

    @property
    def properties_to_log(self) -> dict[str, typing.Any]:
        return {
            "team_id": self.team_id,
            "run_id": self.run_id,
        }


@activity.defn
@with_internal_db_retries
def create_source_templates(inputs: CreateSourceTemplateInputs) -> None:
    create_warehouse_templates_for_source(team_id=inputs.team_id, run_id=inputs.run_id)


@async_to_sync
async def _start_non_billable_resume_workflow(
    temporal: Client, workflow_id: str, inputs: ExternalDataWorkflowInputs
) -> None:
    await temporal.start_workflow(
        "external-data-job",
        inputs,
        id=workflow_id,
        task_queue=settings.DATA_WAREHOUSE_TASK_QUEUE,
    )


@activity.defn
def trigger_schedule_buffer_one_activity(schedule_id: str) -> None:
    schema = ExternalDataSchema.objects.get(id=schedule_id)
    logger = LOGGER.bind(team_id=schema.team.pk)

    info = activity.info()
    billable = (
        ExternalDataJob.objects.filter(
            schema_id=schema.id, workflow_id=info.workflow_id, workflow_run_id=info.workflow_run_id
        )
        .values_list("billable", flat=True)
        .first()
    )

    temporal = sync_connect()

    # The schedule's stored action is always billable, so resuming through it would charge the customer
    # for a sync we told them was free (admin resyncs, corruption rebuilds). Start an ad-hoc run instead.
    if billable is False:
        workflow_id = f"{schema.id}-non-billable-resume-{info.workflow_run_id}"
        logger.debug(f"Starting non-billable resume workflow {workflow_id} for schema {schedule_id}")
        _start_non_billable_resume_workflow(
            temporal,
            workflow_id,
            ExternalDataWorkflowInputs(
                team_id=schema.team_id,
                external_data_source_id=schema.source_id,
                external_data_schema_id=schema.id,
                billable=False,
            ),
        )
        return

    logger.debug(f"Triggering temporal schedule {schedule_id} with policy 'buffer one'")

    trigger_schedule_buffer_one(temporal, schedule_id)


def _started_by_own_schedule(search_attributes: SearchAttributes, schema_id: uuid.UUID | None) -> bool:
    # Temporal sets this on every run a schedule starts, manual triggers included. It comes from the start
    # event, so replay reads the same value.
    scheduled_by = search_attributes.get("TemporalScheduledById") or []
    return any(str(value) == str(schema_id) for value in scheduled_by)


def _reads_complete_table(
    *, incremental_or_append: bool, scheduled_full_refresh: bool, reset_pipeline: bool, is_resumable_source: bool
) -> bool:
    """Whether this run staged the whole table. Incremental and append runs stage only changed rows,
    and a resumable source can pick a run up part way through."""
    if is_resumable_source:
        return False
    return not incremental_or_append or scheduled_full_refresh or bool(reset_pipeline)


# TODO: update retry policies
#
# DETERMINISM: adding, removing, or reordering activities / child-workflow starts in `run` breaks
# every in-flight execution with a non-deterministic replay error on deploy. Gate new commands with
# `workflow.patched("...")`, or on a new `create_job_model` output field that defaults to the skip
# value — see .claude/rules/temporal-workflow-versioning.md.
@workflow.defn(name="external-data-job")
class ExternalDataJobWorkflow(PostHogWorkflow):
    @staticmethod
    def parse_inputs(inputs: list[str]) -> ExternalDataWorkflowInputs:
        loaded = json.loads(inputs[0])
        return ExternalDataWorkflowInputs(**loaded)

    async def _run_import_across_handoffs(
        self,
        job_inputs: ImportDataActivityInputs,
        *,
        start_to_close_timeout: dt.timedelta,
        max_attempts: int,
        source_type: str | None,
    ) -> PipelineResult | None:
        """Run the import activity again after each worker hand-off. Returns None at the hand-off bound.

        A hand-off completes the activity execution, so it uses none of `max_attempts`. Attempts
        that failed before a hand-off still count: the next execution gets what is left, so the
        budget for failures covers the workflow run and not each execution.
        """
        handoffs = 0
        early_handoffs = 0
        prior_attempts = 0
        failed_attempts = 0
        try:
            while True:
                started_at = workflow.now()
                pipeline_result: PipelineResult = await workflow.execute_activity(
                    import_data_activity_sync,
                    dataclasses.replace(
                        job_inputs, handoffs_are_free=True, handoff_count=handoffs, prior_attempts=prior_attempts
                    ),
                    heartbeat_timeout=dt.timedelta(minutes=2),
                    start_to_close_timeout=start_to_close_timeout,
                    retry_policy=RetryPolicy(
                        maximum_attempts=max(1, max_attempts - failed_attempts),
                        non_retryable_error_types=IMPORT_NON_RETRYABLE_ERROR_TYPES,
                    ),
                )
                if not pipeline_result.get("handed_off", False):
                    return pipeline_result

                handoffs += 1
                attempts_used = max(1, pipeline_result.get("handoff_attempts_used", 1))
                prior_attempts += attempts_used
                failed_attempts += attempts_used - 1
                if handoffs >= MAX_IMPORT_HANDOFFS:
                    return None

                ended_early = workflow.now() - started_at < IMPORT_HANDOFF_SETTLED_AFTER
                early_handoffs = early_handoffs + 1 if ended_early else 0
                delay = min(IMPORT_HANDOFF_FIRST_DELAY * 2 ** min(early_handoffs, 10), IMPORT_HANDOFF_MAX_DELAY)
                workflow.logger.info(
                    "Import handed off by a worker that is shutting down, running it again",
                    extra={
                        "handoffs": handoffs,
                        "delay_seconds": delay.total_seconds(),
                        "handoff_made_progress": pipeline_result.get("handoff_made_progress"),
                        "handoff_reason": pipeline_result.get("handoff_reason"),
                    },
                )
                await workflow.sleep(delay)
        finally:
            get_import_handoffs_per_run_metric(source_type).record(handoffs)

    async def _fail_for_worker_restarts(
        self,
        inputs: ExternalDataWorkflowInputs,
        update_inputs: UpdateExternalDataJobStatusInputs,
        *,
        is_v3: bool,
        internal_error: str,
    ) -> None:
        if is_v3:
            # No final batch reached the queue, so the loader can never complete this job.
            # A COMPLETED write would release the pipeline lock and let the buffered run
            # extract the same table again on top of this run's still-queued batches.
            # Set before the buffer-one activity so a failure there cannot skip it.
            update_inputs.status = ExternalDataJob.Status.FAILED
            update_inputs.internal_error = internal_error
            update_inputs.latest_error = WORKER_RESTART_ERROR_MESSAGE
        # Ask the schedule for one more run of this schema, buffered behind the current one.
        schedule_id = str(inputs.external_data_schema_id)
        await workflow.execute_activity(
            trigger_schedule_buffer_one_activity,
            schedule_id,
            start_to_close_timeout=dt.timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

    @workflow.run
    async def run(self, inputs: ExternalDataWorkflowInputs):
        assert inputs.external_data_schema_id is not None

        update_inputs = UpdateExternalDataJobStatusInputs(
            job_id=None,
            status=ExternalDataJob.Status.COMPLETED,
            latest_error=None,
            internal_error=None,
            team_id=inputs.team_id,
            schema_id=str(inputs.external_data_schema_id),
            source_id=str(inputs.external_data_source_id),
            # Deterministic and available immediately, so the finalizer can resolve this run's job.
            workflow_run_id=workflow.info().run_id,
        )

        source_type = None
        # The finally block reads it, so it must exist when job creation itself fails.
        failed_runs_in_a_row = 0
        run_cancelled = False
        consumer_manages_job_status = False
        skip_post_import_activities = False
        workflow_starts_post_import = False
        is_v3 = True
        lock_token = None

        # Every run is V3. A history recorded before this patch scheduled the version check as
        # its first command, so the else branch keeps that command sequence for replay.
        # TODO: swap to workflow.deprecate_patch and delete the else branch once no pre-patch
        # executions remain.
        if not workflow.patched("data-imports-v3-only-2026-10"):
            is_v3 = False
            try:
                version_result = await workflow.execute_activity(
                    check_pipeline_version_activity,
                    CheckPipelineVersionActivityInputs(
                        team_id=inputs.team_id,
                        source_id=inputs.external_data_source_id,
                        schema_id=inputs.external_data_schema_id,
                    ),
                    start_to_close_timeout=dt.timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                is_v3 = version_result.is_v3
            except Exception:
                # Guessing the version is not safe: a buffered CDC schema consumed on v2 records no
                # load position, so the buffer re-merges in full and nothing is ever deleted. Skip
                # the run and let the schedule fire again, matching the lock-not-acquired path.
                # patched() keeps in-flight pre-patch executions replaying their recorded fall-through.
                if workflow.patched("data-imports-skip-run-on-version-check-failure-v1"):
                    workflow.logger.error(
                        "Failed to check pipeline version, skipping run",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )
                    get_version_check_skipped_metric().add(1)
                    return
                workflow.logger.warning(
                    "Failed to check pipeline version, defaulting to V2",
                    extra={"schema_id": str(inputs.external_data_schema_id)},
                )

        # Only a pre-patch replay that recorded a V2 version check skips the lock.
        if is_v3:
            lock_result = None
            try:
                lock_result = await workflow.execute_activity(
                    acquire_v3_pipeline_lock_activity,
                    AcquireV3LockActivityInputs(
                        team_id=inputs.team_id,
                        schema_id=inputs.external_data_schema_id,
                    ),
                    start_to_close_timeout=dt.timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            except Exception:
                workflow.logger.error(
                    "Failed to acquire V3 pipeline lock, skipping run",
                    extra={"schema_id": str(inputs.external_data_schema_id)},
                )

            # Emits no command and returns where the lock-miss branch below returns, because the
            # activity also reports acquired=False. A history that predates the field replays the same way.
            if lock_result is not None and lock_result.organization_deactivated:
                workflow.logger.info(
                    "Run skipped because the organization is deactivated",
                    extra={"schema_id": str(inputs.external_data_schema_id)},
                )
                get_organization_deactivated_skipped_metric().add(1)
                return

            if lock_result is not None and lock_result.deferred:
                # Logs and metrics only, so the command sequence is the same for every reason.
                if lock_result.stood_down_reason:
                    workflow.logger.info(
                        "Run stood down before the lock",
                        extra={
                            "schema_id": str(inputs.external_data_schema_id),
                            "reason": lock_result.stood_down_reason,
                        },
                    )
                else:
                    workflow.logger.info(
                        "Run deferred because this sync keeps failing",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )
                    get_run_deferred_metric().add(1)
                return

            if lock_result is None or not lock_result.acquired:
                workflow.logger.info(
                    "V3 pipeline lock not acquired, skipping",
                    extra={"schema_id": str(inputs.external_data_schema_id)},
                )
                get_v3_lock_skipped_metric().add(1)
                return

            lock_token = lock_result.token

        try:
            # create external data job and trigger activity
            create_external_data_job_inputs = CreateExternalDataJobModelActivityInputs(
                team_id=inputs.team_id,
                schema_id=inputs.external_data_schema_id,
                source_id=inputs.external_data_source_id,
                billable=inputs.billable,
                is_v3=is_v3,
                started_by_schedule=_started_by_own_schedule(
                    workflow.info().search_attributes, inputs.external_data_schema_id
                ),
            )

            create_job_result = await workflow.execute_activity(
                create_external_data_job_model_activity,
                create_external_data_job_inputs,
                start_to_close_timeout=dt.timedelta(minutes=1),
                retry_policy=RetryPolicy(
                    maximum_attempts=1,
                    non_retryable_error_types=["NotNullViolation", "IntegrityError"],
                ),
            )
            # Safety net, to avoid errors if old workers didn't pick up the dataclass yet and still return tuples
            if isinstance(create_job_result, tuple):
                job_id, incremental_or_append, source_type = create_job_result
                schema_name, last_synced_at, emit_signals_enabled = None, None, False
                enrichment_needed = False
                statistics_needed = False
                person_property_sync_enabled = False
                fast_return_eligible = False
                scheduled_full_refresh = False
                repartition_needed = True
                billing_limit_checked = False
                hit_billing_limit = False
                source_templates_needed = True
                import_handoffs_are_free = False
            else:
                job_id = create_job_result.job_id
                incremental_or_append = create_job_result.incremental_or_append
                source_type = create_job_result.source_type
                schema_name = create_job_result.schema_name
                last_synced_at = create_job_result.last_synced_at
                emit_signals_enabled = create_job_result.emit_signals_enabled
                enrichment_needed = create_job_result.enrichment_needed
                statistics_needed = create_job_result.statistics_needed
                person_property_sync_enabled = create_job_result.person_property_sync_enabled
                fast_return_eligible = create_job_result.fast_return_eligible
                scheduled_full_refresh = create_job_result.scheduled_full_refresh
                repartition_needed = create_job_result.repartition_needed
                billing_limit_checked = create_job_result.billing_limit_checked
                hit_billing_limit = create_job_result.hit_billing_limit
                source_templates_needed = create_job_result.source_templates_needed
                import_handoffs_are_free = create_job_result.import_handoffs_are_free
                failed_runs_in_a_row = create_job_result.failed_runs_in_a_row
            update_inputs.job_id = str(job_id) if job_id is not None else None

            # The job-creation activity answers the billing question in the same round trip. The
            # separate check stays for a payload that predates that answer: a history that recorded
            # it must replay it.
            if not billing_limit_checked:
                hit_billing_limit = await workflow.execute_activity(
                    check_billing_limits_activity,
                    CheckBillingLimitsActivityInputs(job_id=job_id, team_id=inputs.team_id),
                    start_to_close_timeout=dt.timedelta(minutes=1),
                    retry_policy=RetryPolicy(
                        initial_interval=dt.timedelta(seconds=10),
                        maximum_interval=dt.timedelta(seconds=60),
                        maximum_attempts=3,
                    ),
                )

            if hit_billing_limit:
                update_inputs.status = ExternalDataJob.Status.BILLING_LIMIT_REACHED
                return

            # Pre-extraction, in-place repartition of any table flagged on a prior run. Runs here — sole
            # writer, lock held, before the merge — so the subsequent merge uses the memory-safe layout.
            # Never fails the sync (errors are swallowed). Skipped when the job-creation activity saw nothing
            # queued and no on-disk measurement due, so the common sync pays no activity round trip. A
            # scheduled full refresh deletes the table before extraction, so rewriting it first is wasted work.
            if job_id is not None and not scheduled_full_refresh and repartition_needed:
                try:
                    await workflow.execute_activity(
                        maybe_repartition_table_activity,
                        RepartitionActivityInputs(
                            team_id=inputs.team_id,
                            schema_id=str(inputs.external_data_schema_id),
                            job_id=str(job_id),
                            source_id=str(inputs.external_data_source_id),
                            reset_pipeline=inputs.reset_pipeline,
                        ),
                        start_to_close_timeout=dt.timedelta(hours=6),
                        heartbeat_timeout=dt.timedelta(minutes=5),
                        retry_policy=RetryPolicy(maximum_attempts=MAX_REPARTITION_ACTIVITY_ATTEMPTS),
                    )
                except Exception:
                    workflow.logger.warning(
                        "Repartition activity failed; continuing with sync on existing layout",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )
            elif job_id is not None:
                # Logged so the Syncs UI/log stream still shows the repartition check ran for the
                # common no-op case — the activity's own start/finish logs only fire when it's called.
                workflow.logger.info(
                    "Repartition scheduling skipped",
                    extra={
                        "schema_id": str(inputs.external_data_schema_id),
                        "repartition_needed": repartition_needed,
                        "scheduled_full_refresh": scheduled_full_refresh,
                    },
                )

            is_resumable_source = False
            if source_type is not None:
                source = SourceRegistry.get_source(source_type)
                # The class can resume, and its mechanism covers a run of this shape. Both halves
                # matter: a class whose resume is narrower than itself would otherwise hand the
                # resumable allowance to every one of its runs, including the ones that restart from
                # row 0 on each of those extra attempts.
                is_resumable_source = isinstance(source, ResumableSource) and source.resume_covers_run(
                    incremental_or_append=incremental_or_append,
                    schema_name=schema_name,
                )

            max_resumable_attempts = MAX_RESUMABLE_SOURCE_RETRIES
            max_incremental_attempts = MAX_INCREMENTAL_SOURCE_RETRIES

            if is_resumable_source:
                import_start_to_close_timeout = dt.timedelta(weeks=1)
                import_max_attempts = max_resumable_attempts
            elif incremental_or_append:
                import_start_to_close_timeout = dt.timedelta(weeks=1)
                import_max_attempts = max_incremental_attempts
            else:
                import_start_to_close_timeout = dt.timedelta(hours=24)
                import_max_attempts = 3

            # Derived from a recorded activity result, so a replay picks the same cap.
            full_import_max_attempts = import_max_attempts
            import_max_attempts = import_retry_budget(import_max_attempts, failed_runs_in_a_row)
            if import_max_attempts != full_import_max_attempts:
                workflow.logger.info(
                    "Retry cap reduced because this sync keeps failing",
                    extra={
                        "schema_id": str(inputs.external_data_schema_id),
                        "failed_runs_in_a_row": failed_runs_in_a_row,
                        "max_attempts": import_max_attempts,
                    },
                )
                get_retry_budget_reduced_metric(source_type=source_type).add(1)

            job_inputs = ImportDataActivityInputs(
                team_id=inputs.team_id,
                run_id=job_id,
                schema_id=inputs.external_data_schema_id,
                source_id=inputs.external_data_source_id,
                reset_pipeline=inputs.reset_pipeline,
                fast_return_eligible=fast_return_eligible,
                scheduled_full_refresh=scheduled_full_refresh,
                on_resumable_retry_budget=is_resumable_source,
            )

            # A hand-off loop schedules the import activity more than once, which a history recorded
            # without it cannot replay. Two things keep replay on the recorded branch. The flag is
            # the output of the job-creation activity, so replay reads the value the first execution
            # saw, and a payload that predates the flag reads False. patched() then marks the
            # histories that took the loop.
            if import_handoffs_are_free and workflow.patched(FREE_IMPORT_HANDOFFS_PATCH_ID):
                handoff_result = await self._run_import_across_handoffs(
                    job_inputs,
                    start_to_close_timeout=import_start_to_close_timeout,
                    max_attempts=import_max_attempts,
                    source_type=source_type,
                )
                if handoff_result is None:
                    await self._fail_for_worker_restarts(
                        inputs,
                        update_inputs,
                        is_v3=is_v3,
                        internal_error=f"The import was handed off {MAX_IMPORT_HANDOFFS} times by workers that were shutting down",
                    )
                    return
                pipeline_result = handoff_result
            else:
                pipeline_result = await workflow.execute_activity(
                    import_data_activity_sync,
                    job_inputs,
                    heartbeat_timeout=dt.timedelta(minutes=2),
                    start_to_close_timeout=import_start_to_close_timeout,
                    retry_policy=RetryPolicy(
                        maximum_attempts=import_max_attempts,
                        non_retryable_error_types=IMPORT_NON_RETRYABLE_ERROR_TYPES,
                    ),
                )

            # Run-finalization ownership (terminal status write, v3 lock release, post-import
            # start) — the full contract lives on the PipelineResult docstring. False on every
            # failure path by construction: a raising activity returns no result, so this line
            # is never reached and the workflow finalizes in `finally`.
            consumer_manages_job_status = pipeline_result.get("consumer_manages_job_status", False)
            skip_post_import_activities = pipeline_result.get("skip_post_import_activities", False)

            # A fast-returned run completed on a negative source probe, before any extraction.
            # Its skip_post_import_activities=True does the actual skipping below; the job row,
            # COMPLETED status and last_synced_at are all written as usual.
            if pipeline_result.get("fast_returned", False):
                get_fast_returned_run_metric(source_type=source_type).add(1)

            # The load-dependent post-import steps have one home: `data-import-post-import`
            # (post_import_job.py). V3 with batches: the load consumer starts it after the final
            # batch is loaded, so the steps must not race the load from here. Everywhere else:
            # this workflow starts it in the finally block, after the COMPLETED status write its
            # resolve activity gates on. Gated on recorded history only: consumer_manages_job_status
            # is activity output, and patched() keeps in-flight pre-patch executions replaying the
            # old command sequence (which still runs the steps inline below).
            consumer_runs_post_import = consumer_manages_job_status and workflow.patched(
                "v3-consumer-post-import-2026-07"
            )
            workflow_starts_post_import = not consumer_runs_post_import and workflow.patched(
                "v2-post-import-workflow-2026-07"
            )
            post_import_in_workflow = consumer_runs_post_import or workflow_starts_post_import

            if pipeline_result.get("should_trigger_cdp_producer", False):
                await start_child_workflow(
                    workflow="dwh-cdp-producer-job",
                    arg=dataclasses.asdict(
                        CDPProducerWorkflowInputs(
                            team_id=inputs.team_id, schema_id=str(inputs.external_data_schema_id), job_id=job_id
                        )
                    ),
                    id=f"dwh-cdp-producer-job-{job_id}",
                    task_queue=str(settings.DATA_WAREHOUSE_CDP_PRODUCER_TASK_QUEUE),
                    parent_close_policy=ParentClosePolicy.ABANDON,
                    retry_policy=RetryPolicy(
                        maximum_attempts=3,
                        non_retryable_error_types=["NondeterminismError"],
                    ),
                )

            if skip_post_import_activities:
                workflow.logger.info(
                    "Skipping post-import activities for externally managed schema",
                    extra={
                        "schema_id": str(inputs.external_data_schema_id),
                        "source_id": str(inputs.external_data_source_id),
                    },
                )
                return

            # Emit signals for new records (if registered for this source type + schema), if FF enabled.
            # Fire-and-forget: runs on its own task queue so it doesn't block the import pipeline.
            if (
                source_type is not None
                and schema_name is not None
                and emit_signals_enabled
                and not post_import_in_workflow
            ):
                # Started by registered workflow name (not class import) so warehouse_sources
                # doesn't import the signals product, which depends on it. See external_product_hooks.
                await workflow.start_child_workflow(
                    "emit-data-import-signals",
                    EmitSignalsActivityInputs(
                        team_id=inputs.team_id,
                        schema_id=inputs.external_data_schema_id,
                        source_id=inputs.external_data_source_id,
                        job_id=job_id,
                        source_type=source_type,
                        schema_name=schema_name,
                        last_synced_at=last_synced_at,
                    ),
                    id=f"emit-data-import-signals-{job_id}",
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                    # TBD: Signals are currently using video export queue as the main one, comment to clarify
                    task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                    # Let the child workflow finish even if the parent completes or fails
                    parent_close_policy=ParentClosePolicy.ABANDON,
                    execution_timeout=dt.timedelta(hours=2),
                )

            # Upsert warehouse columns onto person properties for any enabled person-target source.
            # Fire-and-forget, started by name because it runs on a different task queue (see
            # person_property_sync_job.py). Gated up front (like signals) to avoid a no-op child per sync.
            if source_type is not None and schema_name is not None and person_property_sync_enabled:
                person_property_sync_inputs = PersonPropertySyncActivityInputs(
                    team_id=inputs.team_id,
                    schema_id=inputs.external_data_schema_id,
                    source_id=inputs.external_data_source_id,
                    job_id=job_id,
                    source_type=source_type,
                    schema_name=schema_name,
                    last_synced_at=last_synced_at,
                    complete_table_read=_reads_complete_table(
                        incremental_or_append=incremental_or_append,
                        scheduled_full_refresh=scheduled_full_refresh,
                        reset_pipeline=bool(inputs.reset_pipeline),
                        is_resumable_source=is_resumable_source,
                    ),
                )
                # Keyed per job (not per schema): each sync stages its changed rows under a job-scoped
                # S3 prefix that only its own child consumes. A per-schema id would coalesce a
                # concurrent job's child (WorkflowAlreadyStartedError) and silently drop that job's
                # staged delta — swept as abandoned days later, so those person-property updates were
                # lost. Per-job children can safely run concurrently for one schema: the folder-based
                # snapshot (_write_snapshot_hashes) is concurrency-safe by design. Gated by the
                # person_property_sync_enabled activity field (defaults False for old histories),
                # matching the emit-signals sibling above.
                await workflow.start_child_workflow(
                    "sync-warehouse-person-properties",
                    person_property_sync_inputs,
                    id=f"sync-warehouse-person-properties-{job_id}",
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                    task_queue=settings.DATA_WAREHOUSE_METADATA_TASK_QUEUE,
                    parent_close_policy=ParentClosePolicy.ABANDON,
                    execution_timeout=dt.timedelta(hours=6),
                )

            # Generate semantic descriptions for the synced table. Gated up front on actual need
            # (AI consent AND unannotated columns / missing table description, resolved in
            # create_external_data_job_model_activity) so a steady-state sync — which re-fires every few
            # minutes — doesn't spawn a child that immediately no-ops; the activity re-checks as a safety
            # net and is idempotent. Keyed per schema so only one runs per schema at a time: a concurrent
            # sync gets WorkflowAlreadyStartedError, which we swallow. Fire-and-forget child on the
            # dedicated metadata queue; ABANDON means it never blocks or fails the import.
            if enrichment_needed and not post_import_in_workflow:
                try:
                    await workflow.start_child_workflow(
                        EnrichTableSemanticsWorkflow.run,
                        EnrichTableSemanticsInputs(
                            team_id=inputs.team_id,
                            schema_id=inputs.external_data_schema_id,
                        ),
                        id=f"enrich-warehouse-table-semantics-{inputs.external_data_schema_id}",
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                        task_queue=settings.DATA_WAREHOUSE_METADATA_TASK_QUEUE,
                        parent_close_policy=ParentClosePolicy.ABANDON,
                        execution_timeout=dt.timedelta(minutes=30),
                    )
                except WorkflowAlreadyStartedError:
                    workflow.logger.info(
                        "Semantic enrichment already running for schema, skipping",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )

            # Profile the synced table's columns (null %, min/max, row count) from the Delta log. Gated up
            # front on staleness (feature flag AND stats older than the recompute interval — no data leaves
            # our infra). Keyed per schema so only one runs per schema at a time: a concurrent sync that
            # tries to start a second one gets WorkflowAlreadyStartedError, which we swallow (the running
            # one already covers this schema). The activity itself re-checks recency. Fire-and-forget
            # metadata queue; ABANDON so it never blocks or fails the import.
            if statistics_needed and not post_import_in_workflow:
                try:
                    await workflow.start_child_workflow(
                        ComputeTableStatisticsWorkflow.run,
                        ComputeTableStatisticsInputs(
                            team_id=inputs.team_id,
                            schema_id=inputs.external_data_schema_id,
                        ),
                        id=f"compute-warehouse-table-statistics-{inputs.external_data_schema_id}",
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                        task_queue=settings.DATA_WAREHOUSE_METADATA_TASK_QUEUE,
                        parent_close_policy=ParentClosePolicy.ABANDON,
                        execution_timeout=dt.timedelta(minutes=30),
                    )
                except WorkflowAlreadyStartedError:
                    workflow.logger.info(
                        "Column statistics already running for schema, skipping",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )

            if source_templates_needed:
                await workflow.execute_activity(
                    create_source_templates,
                    CreateSourceTemplateInputs(team_id=inputs.team_id, run_id=job_id),
                    start_to_close_timeout=dt.timedelta(minutes=10),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )

            if not post_import_in_workflow:
                await workflow.execute_activity(
                    calculate_table_size_activity,
                    CalculateTableSizeActivityInputs(
                        team_id=inputs.team_id, schema_id=str(inputs.external_data_schema_id), job_id=job_id
                    ),
                    start_to_close_timeout=dt.timedelta(minutes=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )

                # Start DuckLake copy workflow as a child (fire-and-forget)
                try:
                    await workflow.start_child_workflow(
                        DuckLakeCopyDataImportsWorkflow.run,
                        DataImportsDuckLakeCopyInputs(
                            team_id=inputs.team_id,
                            job_id=job_id,
                            schema_ids=[inputs.external_data_schema_id],
                        ),
                        id=f"ducklake-copy-data-imports-{inputs.team_id}-{inputs.external_data_schema_id}",
                        task_queue=settings.DUCKLAKE_TASK_QUEUE,
                        parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    )
                except WorkflowAlreadyStartedError:
                    workflow.logger.warning(
                        "DuckLake copy already running, skipping",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )

            prepared_queryable_folder = pipeline_result.get("prepared_queryable_folder")
            if prepared_queryable_folder and workflow.patched("data-imports-ducklake-registration-workflow-v1"):
                try:
                    await workflow.start_child_workflow(
                        DuckLakeRegisterDataImportsWorkflow.run,
                        DuckLakeRegisterDataImportsInputs(
                            team_id=inputs.team_id,
                            job_id=job_id,
                            schema_id=inputs.external_data_schema_id,
                            prepared_queryable_folder=prepared_queryable_folder,
                        ),
                        id=build_register_data_imports_workflow_id(
                            team_id=inputs.team_id,
                            schema_id=str(inputs.external_data_schema_id),
                        ),
                        task_queue=settings.DUCKLAKE_TASK_QUEUE,
                        parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                    )
                except WorkflowAlreadyStartedError:
                    workflow.logger.warning(
                        "DuckLake prepared-file registration already running, skipping",
                        extra={"schema_id": str(inputs.external_data_schema_id), "job_id": job_id},
                    )

        except exceptions.ActivityError as e:
            failure = classify_failure(e.cause, is_v3=is_v3, activity_type=e.activity_type)
            # Set before the buffer-one activity so a failure there cannot skip it.
            failure.apply_to(update_inputs)
            if failure.kind == FailureKind.WORKER_SHUTDOWN:
                await self._fail_for_worker_restarts(inputs, update_inputs, is_v3=is_v3, internal_error=str(e.cause))
            elif failure.should_reraise:
                run_cancelled = isinstance(e.cause, exceptions.CancelledError)
                raise
        except Exception as e:
            # Catch all
            update_inputs.internal_error = str(e)
            update_inputs.latest_error = UNEXPECTED_ERROR_MESSAGE
            update_inputs.status = ExternalDataJob.Status.FAILED
            raise
        finally:
            # When the consumer manages job status (pipeline v3), skip the COMPLETED
            # update here — the consumer marks the job completed after loading finishes.
            # Still run for FAILED/billing statuses so extraction-phase errors are recorded.
            skip_status_update = (
                consumer_manages_job_status and update_inputs.status == ExternalDataJob.Status.COMPLETED
            )

            finished_status = update_inputs.status.lower()
            # A cancelled run is a person or our own teardown stopping it, not the source failing.
            # The job still records Failed, but counting it as a failure lets one action that
            # cancels every schema of a source page the failure-rate alert.
            metric_status = CANCELLED_METRIC_STATUS if run_cancelled else finished_status
            get_data_import_finished_metric(
                source_type=source_type,
                status=metric_status,
                streak=failure_streak_label(metric_status, failed_runs_in_a_row),
            ).add(1)

            # This run still owns the v3 lock when no batch reached the loader (extraction failed
            # before producing batches, or a zero-batch run); the loader releases it otherwise.
            # The finalizer below always runs in that case, so it can release the lock after the
            # status write instead of a separate activity. patched() keeps in-flight pre-patch
            # executions replaying the separate release they recorded.
            workflow_releases_lock = is_v3 and bool(lock_token) and not consumer_manages_job_status
            finalizer_releases_lock = workflow_releases_lock and workflow.patched(
                "data-imports-finalizer-releases-v3-lock-2026-09"
            )
            if finalizer_releases_lock:
                update_inputs.release_lock_token = lock_token

            if not skip_status_update:
                await workflow.execute_activity(
                    update_external_data_job_model,
                    update_inputs,
                    start_to_close_timeout=dt.timedelta(minutes=1),
                    retry_policy=RetryPolicy(
                        initial_interval=dt.timedelta(seconds=10),
                        maximum_interval=dt.timedelta(seconds=60),
                        maximum_attempts=0,
                        non_retryable_error_types=["NotNullViolation", "IntegrityError", "DoesNotExist"],
                    ),
                )

            # Pre-patch replay path of the release above. Runs before the post-import start so a
            # raise there (cancellation) can't leave the lock held.
            if workflow_releases_lock and not finalizer_releases_lock and lock_token is not None:
                try:
                    await workflow.execute_activity(
                        release_v3_pipeline_lock_activity,
                        ReleaseV3LockActivityInputs(
                            team_id=inputs.team_id,
                            schema_id=inputs.external_data_schema_id,
                            token=lock_token,
                        ),
                        start_to_close_timeout=dt.timedelta(minutes=1),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                except Exception:
                    workflow.logger.warning(
                        "Failed to release V3 pipeline lock in workflow finally block",
                        extra={"schema_id": str(inputs.external_data_schema_id)},
                    )

            # Post-import must start after the COMPLETED write above: its resolve activity
            # skips every step for a non-completed job. Excluded paths keep their pre-fork
            # behavior — externally managed schemas (skip_post_import_activities) and
            # non-COMPLETED outcomes never ran these steps here either.
            if (
                workflow_starts_post_import
                and not skip_post_import_activities
                and update_inputs.status == ExternalDataJob.Status.COMPLETED
                and update_inputs.job_id is not None
            ):
                try:
                    await workflow.start_child_workflow(
                        PostImportWorkflow.run,
                        PostImportWorkflowInputs(
                            team_id=inputs.team_id,
                            job_id=update_inputs.job_id,
                            schema_id=str(inputs.external_data_schema_id),
                            source_id=str(inputs.external_data_source_id),
                        ),
                        id=build_post_import_workflow_id(update_inputs.job_id),
                        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                        task_queue=settings.DATA_WAREHOUSE_TASK_QUEUE,
                        parent_close_policy=ParentClosePolicy.ABANDON,
                    )
                except WorkflowAlreadyStartedError:
                    workflow.logger.info(
                        "Post-import workflow already started for job, skipping",
                        extra={"job_id": update_inputs.job_id},
                    )
