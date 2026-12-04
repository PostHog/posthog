import base64
import datetime as dt
import contextvars
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from requests import Response, Session
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.depot.settings import (
    ARTIFACTS,
    FAILURE_DIAGNOSES,
    JOB_ATTEMPT_LOGS,
    JOB_ATTEMPTS,
    JOB_METRICS,
    PRIMARY_KEYS,
    RUN_CREATED_AT,
)
from products.warehouse_sources.sources.sdk import (
    DEFAULT_RETRY,
    ResumableSourceManager,
    SourceResponse,
    from_epoch,
    frozen,
    make_tracked_session,
    parse_datetime_value,
)

JSONObject = dict[str, Any]

DEPOT_CI_SERVICE_URL = "https://api.depot.dev/depot.ci.v1.CIService"
REQUEST_TIMEOUT_SECONDS = 60
# When a ListRuns page ends inside a second, the next page skips that second's other runs. A walk with
# another page size ends its pages elsewhere and returns most of them; a run both walks skip is lost
# until Depot fixes its cursor. Depot caps pages at 100.
LIST_RUNS_PAGE_SIZES = (100, 57)
TERMINAL_STATUSES = ["finished", "failed", "cancelled"]
# Each run costs one GetRunStatus call plus one GetWorkflow call per workflow. Read one at a time, a
# reconciliation of retained history outlasts the time a worker stays up between deploys. Stays
# below the connection pool size of 10 that requests gives each host by default.
RUN_FETCH_CONCURRENCY = 8
# A finished run has no failed or cancelled job left to diagnose.
DIAGNOSED_RUN_STATUSES = frozenset({"failed", "cancelled"})
LIST_ARTIFACTS_PAGE_SIZE = 500
# Depot's maximum. Pages also stop at 4 MiB of log text.
JOB_ATTEMPT_LOGS_PAGE_SIZE = 10_000
LOG_READ_RESTART_REQUIRED = "LOG_READ_RESTART_REQUIRED"
MAX_LOG_READ_RESTARTS = 3
# Connect sends every RPC as a POST. Every RPC this source calls is a read, so a retry is as safe as
# a retried GET.
_DEPOT_RETRY = DEFAULT_RETRY.new(allowed_methods=frozenset(DEFAULT_RETRY.allowed_methods or ()) | {"POST"})


@frozen
class DepotResumeState:
    created_after: str | None
    # None when the sync replays only recent runs.
    reconciled_at: str | None
    # The oldest run that an earlier attempt of this sync handed to the pipeline.
    run_created_at: str
    run_id: str
    scanned_through: str | None = None


def _make_session(api_token: str) -> Session:
    return make_tracked_session(
        headers={"Authorization": f"Bearer {api_token}"},
        retry=_DEPOT_RETRY,
        redact_values=(api_token,),
    )


def _post(session: Session, method: str, body: JSONObject) -> Response:
    return session.post(f"{DEPOT_CI_SERVICE_URL}/{method}", json=body, timeout=REQUEST_TIMEOUT_SECONDS)


def _call(session: Session, method: str, body: JSONObject) -> JSONObject:
    response = _post(session, method, body)
    response.raise_for_status()
    return response.json()


def _parse_timestamp(value: dt.datetime | str) -> dt.datetime:
    parsed = parse_datetime_value(value)
    if parsed is None:
        raise ValueError(f"Depot returned an unparseable timestamp: {value!r}")
    return parsed


def _walk_runs(session: Session, repository: str, statuses: list[str], page_size: int) -> Iterator[JSONObject]:
    body: JSONObject = {"repo": repository, "status": statuses, "pageSize": page_size}
    while True:
        page = _call(session, "ListRuns", body)
        yield from page.get("runs", [])
        next_page_token = page.get("nextPageToken")
        if not next_page_token:
            return
        body = {**body, "pageToken": next_page_token}


def _list_runs(
    session: Session, repository: str, statuses: list[str], created_after: dt.datetime | None = None
) -> list[tuple[dt.datetime, JSONObject]]:
    """Oldest first. ListRuns has no time filter, but it lists newest first, so each walk stops at the
    first run older than ``created_after``. The second walk's copy of a run wins, as the fresher status."""
    runs: dict[str, tuple[dt.datetime, JSONObject]] = {}
    for page_size in LIST_RUNS_PAGE_SIZES:
        listed = 0
        for run in _walk_runs(session, repository, statuses, page_size):
            created_at = _parse_timestamp(run["createdAt"])
            if created_after is not None and created_at < created_after:
                break
            runs[run["runId"]] = (created_at, run)
            listed += 1
        if listed < page_size:
            # No page end inside the listing, so nothing was skipped.
            break
    return sorted(runs.values(), key=lambda entry: (entry[0], entry[1]["runId"]))


def _attempt_rows(run: JSONObject, workflow: JSONObject, run_workflow_count: int) -> list[JSONObject]:
    shared_columns = {
        "run_id": run["runId"],
        "run_workflow_count": run_workflow_count,
        "repo": workflow.get("repo"),
        "ref": workflow.get("ref"),
        "sha": workflow.get("sha"),
        "head_sha": workflow.get("headSha"),
        "trigger": workflow.get("trigger"),
        "run_status": workflow.get("runStatus"),
        # The listing's value, so the incremental cursor stays in the clock the listing walk compares.
        "run_created_at": run["createdAt"],
        "run_started_at": workflow.get("runStartedAt"),
        "run_finished_at": workflow.get("runFinishedAt"),
        "workflow_id": workflow["workflowId"],
        "workflow_name": workflow.get("workflowName"),
        "workflow_path": workflow.get("workflowPath"),
        "workflow_status": workflow.get("workflowStatus"),
        "workflow_created_at": workflow.get("workflowCreatedAt"),
        "workflow_started_at": workflow.get("workflowStartedAt"),
        "workflow_finished_at": workflow.get("workflowFinishedAt"),
    }
    rows: list[JSONObject] = []
    for job in workflow.get("jobs", []):
        job_columns = {
            "job_id": job["jobId"],
            "job_key": job.get("jobKey"),
            "job_display_name": job.get("jobDisplayName"),
            "job_status": job.get("status"),
            "job_started_at": job.get("startedAt"),
            "job_finished_at": job.get("finishedAt"),
        }
        for attempt in job.get("attempts", []):
            rows.append(
                {
                    **shared_columns,
                    **job_columns,
                    "attempt_id": attempt["attemptId"],
                    "attempt": attempt.get("attempt"),
                    "attempt_status": attempt.get("status"),
                    "attempt_started_at": attempt.get("startedAt"),
                    "attempt_finished_at": attempt.get("finishedAt"),
                    "sandbox_id": attempt.get("sandboxId"),
                }
            )
    return rows


def _run_attempt_rows(session: Session, run: JSONObject) -> list[JSONObject]:
    # GetRunMetrics would answer in one call, but Depot refuses it with ResourceExhausted for a run
    # with many attempts. GetWorkflow answers for any workflow size, so the run is read per workflow.
    workflows = _call(session, "GetRunStatus", {"runId": run["runId"]}).get("workflows", [])
    return [
        row
        for workflow in workflows
        for row in _attempt_rows(
            run, _call(session, "GetWorkflow", {"workflowId": workflow["workflowId"]}), len(workflows)
        )
    ]


def _attempt_rows_in_run_order(
    session: Session, runs: list[JSONObject]
) -> Iterator[tuple[JSONObject, list[JSONObject]]]:
    # Pool threads start with an empty context, which would strip the team and job labels that the HTTP
    # observer reads. Each fetch runs in its own copy, because one context cannot be entered by two threads.
    context = contextvars.copy_context()
    pool = ThreadPoolExecutor(max_workers=RUN_FETCH_CONCURRENCY, thread_name_prefix="depot-runs")
    try:
        yield from zip(
            runs,
            pool.map(
                lambda run: context.copy().run(_run_attempt_rows, session, run),
                runs,
                buffersize=RUN_FETCH_CONCURRENCY,
            ),
        )
    finally:
        # The consumer can close the generator early, so never block on the fetches still in flight.
        pool.shutdown(wait=False, cancel_futures=True)


def _int_or_none(value: int | str | None) -> int | None:
    # Connect encodes int64 fields as JSON strings.
    return int(value) if value is not None and value != "" else None


def _run_job_metrics_batches(session: Session, run: JSONObject) -> Iterator[list[JSONObject]]:
    # GetRunMetrics fails with ResourceExhausted for a run with many attempts, so metrics are read per job.
    workflows = _call(session, "GetRunStatus", {"runId": run["runId"]}).get("workflows", [])
    for workflow in workflows:
        for job in workflow.get("jobs", []):
            if not job.get("attempts"):
                continue
            metrics = _call(session, "GetJobMetrics", {"jobId": job["jobId"]})
            workflow_context = metrics.get("workflow") or {}
            job_context = metrics.get("job") or {}
            shared_columns = {
                "run_id": run["runId"],
                "run_created_at": run["createdAt"],
                "workflow_id": workflow["workflowId"],
                "workflow_name": workflow_context.get("name"),
                "workflow_path": workflow_context.get("workflowPath"),
                "job_id": job["jobId"],
                "job_key": job_context.get("jobKey"),
                "job_status": job_context.get("status"),
                "job_conclusion": job_context.get("conclusion"),
                "snapshot_at": metrics.get("snapshotAt"),
            }
            rows: list[JSONObject] = []
            for summary in metrics.get("attempts", []):
                attempt = summary.get("attempt") or {}
                availability = summary.get("availability") or {}
                stats = summary.get("stats") or {}
                rows.append(
                    {
                        **shared_columns,
                        "attempt_id": attempt["attemptId"],
                        "attempt": attempt.get("attempt"),
                        "attempt_status": attempt.get("status"),
                        "attempt_conclusion": attempt.get("conclusion"),
                        "attempt_started_at": attempt.get("startedAt"),
                        "attempt_finished_at": attempt.get("finishedAt"),
                        "sandbox_id": attempt.get("sandboxId"),
                        "availability": availability.get("reason"),
                        "sample_count": stats.get("sampleCount"),
                        "peak_cpu_utilization": stats.get("peakCpuUtilization"),
                        "average_cpu_utilization": stats.get("averageCpuUtilization"),
                        "peak_memory_utilization": stats.get("peakMemoryUtilization"),
                        "average_memory_utilization": stats.get("averageMemoryUtilization"),
                        "peak_memory_usage_bytes": _int_or_none(stats.get("peakMemoryUsageBytes")),
                        "average_memory_usage_bytes": stats.get("averageMemoryUsageBytes"),
                        "observed_started_at": stats.get("observedStartedAt"),
                        "observed_finished_at": stats.get("observedFinishedAt"),
                    }
                )
            if rows:
                yield rows


def _run_artifact_batches(session: Session, run: JSONObject) -> Iterator[list[JSONObject]]:
    body: JSONObject = {"runId": run["runId"], "pageSize": LIST_ARTIFACTS_PAGE_SIZE}
    while True:
        page = _call(session, "ListArtifacts", body)
        rows = [
            {
                "artifact_id": artifact["artifactId"],
                "run_id": run["runId"],
                "run_created_at": run["createdAt"],
                "workflow_id": artifact.get("workflowId"),
                "workflow_path": artifact.get("workflowPath"),
                "job_id": artifact.get("jobId"),
                "job_key": artifact.get("jobKey"),
                "attempt_id": artifact.get("attemptId"),
                "attempt": artifact.get("attempt"),
                "name": artifact.get("name"),
                "size_bytes": _int_or_none(artifact.get("sizeBytes")),
                "created_at": artifact.get("createdAt"),
            }
            for artifact in page.get("artifacts", [])
        ]
        if rows:
            yield rows
        next_page_token = page.get("nextPageToken")
        if not next_page_token:
            return
        body = {**body, "pageToken": next_page_token}


def _run_failure_diagnosis_batches(session: Session, run: JSONObject) -> Iterator[list[JSONObject]]:
    if run.get("status") not in DIAGNOSED_RUN_STATUSES:
        return
    diagnosis = _call(
        session,
        "GetFailureDiagnosis",
        {"targetId": run["runId"], "targetType": "FAILURE_DIAGNOSIS_TARGET_TYPE_RUN"},
    )
    rows = [
        {
            "run_id": run["runId"],
            "run_created_at": run["createdAt"],
            "run_status": run.get("status"),
            "fingerprint": group["fingerprint"],
            "source": group.get("source"),
            "count": group.get("count"),
            "error_message": group.get("errorMessage"),
            "error_message_truncated": group.get("errorMessageTruncated"),
            "diagnosis": group.get("diagnosis"),
            "possible_fix": group.get("possibleFix"),
            "representatives": group.get("representatives", []),
            "omitted_representative_count": group.get("omittedRepresentativeCount"),
        }
        for group in diagnosis.get("failureGroups", [])
    ]
    if rows:
        yield rows


def _log_read_restart_required(response: Response) -> bool:
    """Depot sends this ErrorInfo reason when the earlier pages of a log read can no longer be continued."""
    if response.ok:
        return False
    try:
        details = response.json().get("details") or []
    except ValueError:
        return False
    for detail in details:
        if LOG_READ_RESTART_REQUIRED in str(detail.get("debug") or ""):
            return True
        value = detail.get("value") or ""
        try:
            # Connect sends the detail as protobuf in unpadded base64. The reason is a plain string field in it.
            if LOG_READ_RESTART_REQUIRED.encode() in base64.b64decode(value + "=" * (-len(value) % 4)):
                return True
        except ValueError:
            continue
    return False


def _log_row(line: JSONObject, attempt_columns: JSONObject) -> JSONObject:
    # Connect leaves out fields that hold their zero value, such as stream 0 (stdout) or a line outside any step.
    timestamp_ms = _int_or_none(line.get("timestampMs")) or 0
    return {
        **attempt_columns,
        "step_key": line.get("stepKey", ""),
        "step_id": line.get("stepId") or None,
        "step_name": line.get("stepName") or None,
        "stream": line.get("stream", 0),
        "line_number": line.get("lineNumber", 0),
        "timestamp_ms": timestamp_ms,
        "logged_at": from_epoch(timestamp_ms, "ms"),
        "body": line.get("body", ""),
    }


def _attempt_log_batches(session: Session, attempt_columns: JSONObject) -> Iterator[list[JSONObject]]:
    body: JSONObject = {
        "attemptId": attempt_columns["attempt_id"],
        "order": "asc",
        "pageSize": JOB_ATTEMPT_LOGS_PAGE_SIZE,
    }
    restarts = 0
    # Lines arrive in (timestamp, line number) order. After a restart, the lines up to the last position
    # handed on are skipped, so a page is never yielded twice. Lines at that position are compared by key.
    last_position: tuple[int, int] | None = None
    keys_at_last_position: set[tuple[str, int]] = set()
    skip_through: tuple[tuple[int, int], frozenset[tuple[str, int]]] | None = None
    while True:
        response = _post(session, "GetJobAttemptLogs", body)
        if "pageToken" in body and restarts < MAX_LOG_READ_RESTARTS and _log_read_restart_required(response):
            # An attempt ID pins the read, so a read without a token is the same as the token Depot returns.
            restarts += 1
            if last_position is not None:
                skip_through = (last_position, frozenset(keys_at_last_position))
            body = {key: value for key, value in body.items() if key != "pageToken"}
            continue
        response.raise_for_status()
        page = response.json()
        lines = page.get("lines", [])
        rows: list[JSONObject] = []
        for line in lines:
            row = _log_row(line, attempt_columns)
            position = (row["timestamp_ms"], row["line_number"])
            key = (row["step_key"], row["stream"])
            if skip_through is not None and (
                position < skip_through[0] or (position == skip_through[0] and key in skip_through[1])
            ):
                continue
            if position != last_position:
                last_position, keys_at_last_position = position, set()
            keys_at_last_position.add(key)
            rows.append(row)
        if rows:
            yield rows
        # A token comes with every page that has lines, so a finished read ends on hasMore. Depot leaves
        # hasMore unset for reads without options, and then an empty page ends the read.
        has_more = page.get("hasMore")
        next_page_token = page.get("nextPageToken")
        if not next_page_token or not (bool(lines) if has_more is None else has_more):
            return
        body = {**body, "pageToken": next_page_token}


def _run_job_attempt_log_batches(session: Session, run: JSONObject) -> Iterator[list[JSONObject]]:
    workflows = _call(session, "GetRunStatus", {"runId": run["runId"]}).get("workflows", [])
    for workflow in workflows:
        for job in workflow.get("jobs", []):
            for attempt in job.get("attempts", []):
                yield from _attempt_log_batches(
                    session,
                    {
                        "run_id": run["runId"],
                        "run_created_at": run["createdAt"],
                        "workflow_id": workflow["workflowId"],
                        "workflow_name": workflow.get("name"),
                        "workflow_path": workflow.get("workflowPath"),
                        "job_id": job["jobId"],
                        "job_key": job.get("jobKey"),
                        "attempt_id": attempt["attemptId"],
                        "attempt": attempt.get("attempt"),
                    },
                )


def _run_job_attempt_batches(session: Session, run: JSONObject) -> Iterator[list[JSONObject]]:
    rows = _run_attempt_rows(session, run)
    if rows:
        yield rows


_RUN_BATCHES: dict[str, Callable[[Session, JSONObject], Iterator[list[JSONObject]]]] = {
    JOB_ATTEMPTS: _run_job_attempt_batches,
    JOB_METRICS: _run_job_metrics_batches,
    ARTIFACTS: _run_artifact_batches,
    FAILURE_DIAGNOSES: _run_failure_diagnosis_batches,
    JOB_ATTEMPT_LOGS: _run_job_attempt_log_batches,
}


def depot_source(
    api_token: str,
    repository: str,
    created_after: dt.datetime | str | None,
    reconciled_at: str | None,
    resumable_source_manager: ResumableSourceManager[DepotResumeState],
    logger: FilteringBoundLogger,
    on_complete: Callable[[str | None, str | None], None],
    endpoint: str = JOB_ATTEMPTS,
) -> SourceResponse:
    run_batches = _RUN_BATCHES[endpoint]

    def items() -> Iterator[list[JSONObject]]:
        resume = resumable_source_manager.load_state()
        # A resumed attempt keeps the window of the first attempt, so a long reconciliation finishes across restarts.
        start = resume.created_after if resume is not None else created_after
        window_reconciled_at = resume.reconciled_at if resume is not None else reconciled_at
        lower_bound = _parse_timestamp(start) if start is not None else None
        window_start = lower_bound.isoformat() if lower_bound is not None else None
        session = _make_session(api_token)
        listed = _list_runs(session, repository, TERMINAL_STATUSES, lower_bound)
        scanned_through = (
            resume.scanned_through if resume is not None else (listed[-1][1]["createdAt"] if listed else None)
        )
        if resume is not None:
            resume_key = (_parse_timestamp(resume.run_created_at), resume.run_id)
            listed = [entry for entry in listed if (entry[0], entry[1]["runId"]) < resume_key]
        # Newest first, so a sync that stops partway has already stored the runs that no earlier sync read.
        runs = [run for _, run in reversed(listed)]
        logger.info(
            "depot_ci.runs_to_sync",
            endpoint=endpoint,
            run_count=len(runs),
            created_after=window_start,
            resumed=resume is not None,
        )
        runs_and_batches = (
            ((run, [rows]) for run, rows in _attempt_rows_in_run_order(session, runs))
            if endpoint == JOB_ATTEMPTS
            else ((run, run_batches(session, run)) for run in runs)
        )
        for run, batches in runs_and_batches:
            # A run's checkpoint must not skip child pages that the pipeline has not received.
            pending = None
            for rows in batches:
                if pending is not None:
                    yield pending
                pending = rows
            resumable_source_manager.save_state(
                DepotResumeState(
                    created_after=window_start,
                    reconciled_at=window_reconciled_at,
                    run_created_at=run["createdAt"],
                    run_id=run["runId"],
                    scanned_through=scanned_through,
                )
            )
            if pending is not None:
                yield pending
            resumable_source_manager.safe_point()
        on_complete(window_reconciled_at, scanned_through)

    return SourceResponse(
        name=endpoint,
        items=items,
        primary_keys=PRIMARY_KEYS[endpoint],
        partition_mode="datetime",
        partition_format="week",
        partition_keys=[RUN_CREATED_AT],
        # Descending defers the watermark save to the end of the sync, so a replay that stops partway cannot move it back.
        sort_mode="desc",
        # Rows become durable per chunk, and the default chunk holds a whole first sync of a busy repository.
        chunk_size=5_000,
        on_complete=resumable_source_manager.clear_state,
    )


def validate_credentials(api_token: str, repository: str) -> tuple[bool, str | None]:
    response = _post(_make_session(api_token), "ListRuns", {"repo": repository, "pageSize": 1})
    if response.status_code == 401:
        return False, "Depot didn't accept this API token. Check that you copied the whole token and try again."
    if response.status_code == 403:
        return (
            False,
            "This API token can't read Depot CI runs. Create an organization API token in your Depot organization settings and try again.",
        )
    if not response.ok:
        return (
            False,
            f"Couldn't list Depot CI runs for {repository} (HTTP {response.status_code}). Check the repository and try again.",
        )
    return True, None
