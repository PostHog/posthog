import re
import datetime as dt
from typing import TYPE_CHECKING, NoReturn
from urllib.parse import urlparse
from uuid import UUID

from django.conf import settings
from django.db import transaction

from structlog.contextvars import bind_contextvars
from temporalio.exceptions import ApplicationError

from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.asyncpa import INVALID_MESSAGE_FORMAT_ERROR, InvalidMessageFormat
from posthog.temporal.common.logger import get_logger

from products.data_modeling.backend.facade.api import (
    HasDependentsError,
    clear_node_suspension,
    delete_node_from_dag,
    is_node_suspended,
    mark_node_suspended,
    query_fingerprint,
    suspension_reset_at,
    suspension_state,
)
from products.data_modeling.backend.facade.models import (
    DataModelingJob,
    DataModelingJobEngine,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
)
from products.data_modeling.backend.temporal.activities.preempt_dag_run import ABANDONED_ERROR
from products.endpoints.backend.facade.temporal import check_orphaned_saved_query_deletable
from products.managed_warehouse.backend.facade.contracts import TRINO_INSTANCE_REPLACED_ERROR_PREFIX

# Suspension state lives in products/data_modeling/backend/logic/node_suspension.py, alongside the
# API and DAG-sync paths that clear it. Re-exported so the activities keep importing from here.
__all__ = [
    "CONSECUTIVE_FAILURES_TO_SUSPEND",
    "bind_data_modeling_log_context",
    "clear_node_suspension",
    "clear_node_suspension_for_engine",
    "count_leading_failures",
    "get_previous_jobs",
    "is_externally_aborted",
    "built_through_error",
    "progress_saved_error",
    "saved_progress",
    "is_node_suspended",
    "mark_node_suspended",
    "maybe_suspend_node_for_engine",
    "retire_orphaned_endpoint_saved_query",
    "starts_a_failure_streak",
    "strip_hostname_from_error",
    "update_node_system_properties",
]

if TYPE_CHECKING:
    from django.db.models import QuerySet

LOGGER = get_logger(__name__)

# Consecutive failed jobs (per engine) before a node is suspended from future DAG runs.
CONSECUTIVE_FAILURES_TO_SUSPEND = 5

# Shared with quality_block_materialization so the counter below can recognize its job rows.
QUALITY_BLOCKED_ERROR_PREFIX = "Not published:"


def get_previous_jobs(
    saved_query_id: UUID, current_job: DataModelingJob, count: int, ignore_inconclusive: bool = False
) -> "QuerySet[DataModelingJob]":
    """Get the runs of a saved query that came before this one.

    Bounded by the current job's own timestamp rather than just excluding its id: a DAG run judges
    a failure once every sibling has finished, so a "Sync now" of the same view can land in between
    and would otherwise be read as what came before it.
    """
    jobs = (
        DataModelingJob.objects.filter(
            saved_query_id=saved_query_id,
            engine=DataModelingJobEngine.CLICKHOUSE,
            created_at__lt=current_job.created_at,
        )
        # a skipped run never executed, so it is evidence of neither health nor failure. Leaving it
        # in lets one upstream outage clear a timeout streak that is about to pause the schedule.
        .exclude(status=DataModelingJobStatus.SKIPPED)
    )
    if ignore_inconclusive:
        # Neither status says whether the query recovered: a cancel is our doing (preemption, a
        # deploy), and a run still marked running either is one, or was abandoned by a dead worker.
        # The timeout counter keeps treating both as a break, deliberately.
        jobs = jobs.exclude(status__in=(DataModelingJobStatus.CANCELLED, DataModelingJobStatus.RUNNING))
    return jobs.order_by("-created_at")[:count]


def starts_a_failure_streak(saved_query_id: UUID, current_job: DataModelingJob) -> bool:
    """True when this failure is the edge into a streak, so repeats of an ongoing one stay quiet."""
    previous_job = get_previous_jobs(saved_query_id, current_job, 1, ignore_inconclusive=True).first()
    return previous_job is None or previous_job.status != DataModelingJobStatus.FAILED


# The test before adding a marker is "was the query denied the chance to fail on its own merits",
# NOT "was this our fault" - a query that exhausts memory is one we do want suspended.
EXTERNALLY_ABORTED_MARKERS = (
    "Code: 202",  # TOO_MANY_SIMULTANEOUS_QUERIES
    # ATTEMPT_TO_READ_AFTER_EOF from a remote shard that dropped the connection mid-query. The same
    # code also covers a parse that runs out of input, which is the query's fault, so match the
    # receive context and not the code.
    "Attempt to read after eof: while receiving packet from",
    "Cannot connect to host",
    "Connection refused",
    # our own egress proxy was unreachable, so nothing left the cluster - the trailing colon keeps a
    # customer column of the same name out of the match, as with the two below
    "ProxyConnectionError: ",
    # the trailing colon is load-bearing: it keeps a customer column of the same name out of the match
    "QueueEmpty: ",  # no root node to start from, so the graph was refused rather than the query
    "Preempted: ",
    "not aligned with the specified scalar type",
    ABANDONED_ERROR,
    # the query ran and produced rows; only the publish was refused
    QUALITY_BLOCKED_ERROR_PREFIX,
)

# Trino errors echo identifiers from the query into their message, so these only match at the start of
# the error, where the client writes the error type and name before any message text.
TRINO_INFRA_ERROR_PATTERN = re.compile(
    r"Trino\w*Error\(type=\w+, name=("
    # the whole cluster ran out of memory. A query over its own memory limit fails with an
    # EXCEEDED_*_MEMORY_LIMIT name and still counts.
    r"CLUSTER_OUT_OF_MEMORY"
    # a worker node crashed or stopped answering, so the query never got to finish
    r"|TOO_MANY_REQUESTS_FAILED"
    # workers lost contact while passing data between stages
    r"|PAGE_TRANSPORT_TIMEOUT"
    r"),"
    # Trino replaced the instance that ran the query. An operator can also kill a runaway query with
    # this name, which still counts, so only the replacement message matches. A kill message holds no
    # text from the query.
    r'|Trino\w*Error\(type=\w+, name=ADMINISTRATIVELY_KILLED, message="[^"]*the Trino instance running it was being replaced'
    rf"|{re.escape(TRINO_INSTANCE_REPLACED_ERROR_PREFIX)}"
    # the gateway refused the query with an HTTP 403 before any cluster ran it
    r"|error 403: b'This tenant is not admitted to the pool yet"
    # gateway failures do not identify model faults, so they must not count toward suspension
    r"|error 50[234]:"
    # the Trino client failed to connect while it submitted the statement, so no cluster received the
    # query. A read timeout comes later, when the cluster may already hold the statement.
    r"|failed to execute: HTTPSConnectionPool\([^)]*\): Max retries exceeded with url: /v1/statement "
    r"\(Caused by (?:ProxyError|NewConnectionError|NameResolutionError|ConnectTimeoutError)\("
)

# A broken link between two ClickHouse nodes. A shard rethrows its own NETWORK_ERROR, such as an
# unreachable source host that the model reads, with the same Remote step appended. So match only the
# node-to-node transport steps and not the code. Anchored at the start of a code 210 error, because
# query text that ClickHouse echoes into other errors can spell the same steps.
INTERNODE_NETWORK_ERROR_PATTERN = re.compile(
    r"(?:ClickHouseError: )?Code: 210\. DB::Exception: [^\n]*?"
    r"(?:while receiving packet from [^\n]*|While executing ExternalTableSink: )While executing Remote\. \(NETWORK_ERROR\)"
)

STREAM_FAULT_ERROR_PREFIXES = (
    # the Arrow stream broke and carried no ClickHouse error, so nothing says the query failed
    f"{InvalidMessageFormat.__name__}: {INVALID_MESSAGE_FORMAT_ERROR}: ",
    # older job rows record the same stream fault with this text
    f"{InvalidMessageFormat.__name__}: Encapsulated IPC message format must begin with continuation bytes, received: ",
    # The response was cut short. The client raises the query's own error from the query log when
    # there is one, so this only remains when nothing says the query failed. Older rows lack the class.
    "ClientPayloadError: Response payload is not completed: ",
    "Response payload is not completed: ",
)

# Failures of the worker's own setup, matched by prefix so query text cannot match.
WORKER_FAULT_ERROR_PREFIXES = (
    # the worker's own Postgres host, which is the same for every model
    "OperationalError: [Errno -3] Temporary failure in name resolution",
    "OperationalError: [Errno -2] Name or service not known",
    "OperationalError: server login has been failing, cached error: ",
    # the worker lacks its Postgres link settings, so the query was never sent
    "ValueError: CLICKHOUSE_HOGQL_RDSPROXY env vars missing",
    # Temporal cancelled the activity before the query finished
    "Managed warehouse shadow activity did not finalize: Activity cancelled",
)

# S3 throttled the model's Delta table bucket, which only delta-rs talks to. The error code is in
# the XML body that S3 returns. Opening a table stores both prefixes, a write stores the class only,
# and older rows store the kernel prefix only.
S3_THROTTLED_ERROR_PATTERN = re.compile(
    r"(?:OSError: )?(?:Kernel error -> )?Generic S3 error\b.*<Code>SlowDown</Code>", re.DOTALL
)

SUSPENDED_ERROR_PREFIX = (
    f"This model has been suspended after {CONSECUTIVE_FAILURES_TO_SUSPEND} consecutive failed "
    "materializations. Error: "
)


PROGRESS_SAVED_PREFIX = "Built through "
PROGRESS_SAVED_SENTENCE = "Progress is saved, and the next run continues from there."


def _readable_key(through: object) -> str:
    """A saved key as a person reads it: a datetime in UTC with no offset, anything else as it is."""
    if isinstance(through, dt.datetime):
        if through.tzinfo is None:
            return through.strftime("%Y-%m-%d %H:%M:%S")
        return through.astimezone(dt.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return str(through)


def progress_saved_error(through: object, error: str) -> str:
    """The error of a failed job that saved progress, which says how far the build got."""
    return built_through_error(through, f"{PROGRESS_SAVED_SENTENCE} Last error: {error}")


def built_through_error(through: object, error: str) -> str:
    """``error`` after how far the build got. Without the progress-saved sentence, so a failure that no
    later run gets past still counts toward suspension."""
    return f"{PROGRESS_SAVED_PREFIX}{_readable_key(through)} so far. {error}"


def saved_progress(error: str) -> bool:
    """A failed job that moved the build forward is partly done, not stuck, so it is no suspension
    strike. A window that cannot finish moves nothing on the next run, so that run still counts."""
    error = error.removeprefix(SUSPENDED_ERROR_PREFIX)
    return error.startswith(PROGRESS_SAVED_PREFIX) and PROGRESS_SAVED_SENTENCE in error


def is_externally_aborted(error: str) -> bool:
    if any(marker in error for marker in EXTERNALLY_ABORTED_MARKERS):
        return True
    error = error.removeprefix(SUSPENDED_ERROR_PREFIX)
    return (
        error.startswith(STREAM_FAULT_ERROR_PREFIXES + WORKER_FAULT_ERROR_PREFIXES)
        or INTERNODE_NETWORK_ERROR_PATTERN.match(error) is not None
        or TRINO_INFRA_ERROR_PATTERN.match(error) is not None
        or S3_THROTTLED_ERROR_PATTERN.match(error) is not None
    )


def bind_data_modeling_log_context(team_id: int, saved_query_id: UUID | str) -> None:
    """Route this activity's log lines to `log_entries` under the saved query's id.

    The v2 workflow types aren't mapped in `resolve_log_source` (their workflow ids carry a node
    id, not the saved query id the UI queries by), so without this event-level override every
    produced line lands under `temporal_workflow` and the run-history modal shows no logs.
    """
    bind_contextvars(team_id=team_id, log_source="data_modeling_run", log_source_id=str(saved_query_id))


# Regex patterns for stripping hostnames from ClickHouse error messages
# Matches patterns like: "(from chi-xxx.svc.cluster.local:9000)" or "(from 10.0.0.1:9000)"
_HOSTNAME_FROM_PATTERN = re.compile(r"\(from\s+[^\s\)]+:\d+\)")
# Matches patterns like: "Received from chi-xxx.svc.cluster.local:9000" or "Received from 10.0.0.1:9000"
_HOSTNAME_RECEIVED_PATTERN = re.compile(r"Received from\s+[^\s:]+:\d+")


_INTERNAL_STORAGE_PLACEHOLDER = "[internal storage]"
# A URL ends at whitespace, a quote, a comma or a closing bracket, which is how ClickHouse delimits
# the arguments of the `s3(...)` and `deltaLake(...)` calls it echoes. The lookbehind leaves the
# punctuation that ends a clause, as in "Cannot open <url>: timeout", in the message.
_URL_REST = r"""[^\s'"`,)\]]*(?<![.:;])"""


def _internal_storage_url_pattern() -> re.Pattern[str] | None:
    """Match URLs that point at the warehouse bucket this deployment writes to.

    Only that bucket is matched. The URL of a bucket the user connected themselves stays in the
    error, because it tells them which of their own resources the query could not read.
    """
    try:
        bucket_url_host = urlparse(settings.BUCKET_URL or "").netloc
    except ValueError:
        # A malformed setting must not stop a failed run from being recorded.
        bucket_url_host = ""
    buckets = {bucket_url_host, settings.DATAWAREHOUSE_BUCKET or ""} - {""}
    prefixes: list[str] = []
    for bucket in sorted(buckets):
        name = re.escape(bucket)
        prefixes.append(rf"s3a?://{name}(?![\w.-])")
        prefixes.append(rf"https?://{name}\.s3[\w.-]*\.amazonaws\.com")
        prefixes.append(rf"https?://s3[\w.-]*\.amazonaws\.com/{name}(?![\w.-])")
    if settings.DATAWAREHOUSE_BUCKET_DOMAIN:
        prefixes.append(rf"https?://{re.escape(settings.DATAWAREHOUSE_BUCKET_DOMAIN)}(?![\w.-])")
    if not prefixes:
        return None
    return re.compile(rf"(?:{'|'.join(prefixes)}){_URL_REST}", re.IGNORECASE)


def strip_hostname_from_error(error_message: str) -> str:
    """Strip internal infrastructure details from an error message before a user sees it.

    The original message should still be logged internally for debugging.

    Common patterns stripped:
    - "(from chi-xxx.svc.cluster.local:9000)" -> "(from [host])"
    - "Received from chi-xxx.svc.cluster.local:9000" -> "Received from [host]"
    - A URL in the warehouse bucket -> "[internal storage]"
    """
    result = _HOSTNAME_FROM_PATTERN.sub("(from [host])", error_message)
    result = _HOSTNAME_RECEIVED_PATTERN.sub("Received from [host]", result)
    storage_urls = _internal_storage_url_pattern()
    if storage_urls is not None:
        result = storage_urls.sub(_INTERNAL_STORAGE_PLACEHOLDER, result)
    return result


def update_node_system_properties(
    node: Node,
    *,
    status: str,
    job_id: str,
    rows: int | None = None,
    duration_seconds: float | None = None,
    error: str | None = None,
) -> None:
    properties: dict = node.properties or {}
    system = properties.get("system", {})

    system["last_run_at"] = dt.datetime.now(dt.UTC).isoformat()
    system["last_run_status"] = status
    system["last_run_job_id"] = job_id
    if rows is not None:
        system["last_run_rows"] = rows
    if duration_seconds is not None:
        system["last_run_duration_seconds"] = duration_seconds
    if error is not None:
        system["last_run_error"] = error
    elif "last_run_error" in system:
        system["last_run_error"] = None

    properties["system"] = system
    node.properties = properties


def count_leading_failures(saved_query_id: UUID, engine: str, *, since: str | None = None) -> int:
    jobs = DataModelingJob.objects.filter(saved_query_id=saved_query_id, engine=str(engine)).exclude(
        # a skipped node never ran, so it is evidence of neither health nor failure. Counting it
        # either way lets an upstream outage decide whether a broken node ever gets suspended.
        status=DataModelingJobStatus.SKIPPED
    )
    if since is not None:
        # Otherwise the failures that caused the suspension are still the most recent jobs, and one
        # new failure re-suspends the node we just resumed.
        jobs = jobs.filter(created_at__gt=dt.datetime.fromisoformat(since))
    rows = jobs.order_by("-created_at").values_list("status", "error")[:CONSECUTIVE_FAILURES_TO_SUSPEND]
    count = 0
    for status, error in rows:
        if status != DataModelingJobStatus.FAILED or is_externally_aborted(error or "") or saved_progress(error or ""):
            break
        count += 1
    return count


@database_sync_to_async_pool
def maybe_suspend_node_for_engine(
    *,
    node_id: str,
    team_id: int,
    dag_id: str,
    saved_query_id: UUID,
    engine: str,
    reason: str,
    job_id: str,
) -> bool:
    """Suspend the node for an engine if its last N jobs for it all failed. True only on transition."""
    with transaction.atomic():
        node = Node.objects.select_for_update().get(id=node_id, team_id=team_id, dag_id=dag_id)
        if is_node_suspended(node, engine):
            return False
        since = suspension_reset_at(node, engine)
        if count_leading_failures(saved_query_id, engine, since=since) < CONSECUTIVE_FAILURES_TO_SUSPEND:
            return False
        fingerprint = query_fingerprint(
            DataWarehouseSavedQuery.objects.filter(id=saved_query_id).values_list("query", flat=True).first()
        )
        mark_node_suspended(node, engine=engine, reason=reason, job_id=job_id, fingerprint=fingerprint)
        node.save()
    # Only ClickHouse serves queries, so a marker on a shadow engine stopped the comparison run,
    # not the model the customer reads.
    if str(engine) == DataModelingJobEngine.CLICKHOUSE.value:
        job = DataModelingJob.objects.get(id=job_id)
        job.error = f"{SUSPENDED_ERROR_PREFIX}{job.error}"
        job.save(update_fields=["error"])
    return True


@database_sync_to_async_pool
def was_suspended_by_job(*, node_id: str, team_id: int, dag_id: str, engine: str, job_id: str) -> bool:
    """True when this job's failure is the one recorded as suspending the node.

    A retry of the failing activity no longer sees the transition, so this is how it still knows.
    """
    node = Node.objects.get(id=node_id, team_id=team_id, dag_id=dag_id)
    return (suspension_state(node).get(str(engine)) or {}).get("job_id") == job_id


@database_sync_to_async_pool
def clear_node_suspension_for_engine(*, node_id: str, team_id: int, dag_id: str, engine: str) -> bool:
    with transaction.atomic():
        node = Node.objects.select_for_update().get(id=node_id, team_id=team_id, dag_id=dag_id)
        if not is_node_suspended(node, engine):
            return False
        clear_node_suspension(node, engine=engine)
        node.save()
    return True


def retire_orphaned_endpoint_saved_query(saved_query: DataWarehouseSavedQuery, error: Exception) -> NoReturn:
    """Retire an endpoint saved query that no endpoint version points at, then stop the run.

    Its query is rebuilt from the version on every run, so without one every run fails. The failure is ours,
    not the customer's, so it must not count toward suspension: the failure handler skips a deleted saved
    query. A saved query that something still reads is kept, and the run fails as before.
    """
    try:
        # Readers that name the table without a DAG edge (other views, active endpoints) are checked too.
        check_orphaned_saved_query_deletable(saved_query.team_id, saved_query.id)
        with transaction.atomic():
            delete_node_from_dag(saved_query)
            saved_query.revert_materialization()
            saved_query.soft_delete()
    except HasDependentsError:
        LOGGER.warning(
            "Orphaned endpoint saved query has dependents, not retiring it",
            team_id=saved_query.team_id,
            saved_query_id=str(saved_query.id),
        )
    else:
        LOGGER.warning(
            "Retired orphaned endpoint saved query", team_id=saved_query.team_id, saved_query_id=str(saved_query.id)
        )
    raise ApplicationError(str(error), type=type(error).__name__, non_retryable=True) from error
