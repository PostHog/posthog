import json
import time
import datetime
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from posthog.event_usage import AnalyticsProps
from uuid import UUID

from django.conf import settings
from django.db import OperationalError, ProgrammingError, connection
from django.db.models import Model
from django.utils import timezone

import requests
import posthoganalytics
from celery import Task, shared_task
from clickhouse_driver.errors import UnknownPacketFromServerError
from prometheus_client import Counter, Gauge
from redis import Redis
from redis.exceptions import RedisError
from rest_framework.exceptions import APIException
from structlog import get_logger

from posthog.hogql.constants import LimitContext

from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded, limit_concurrency
from posthog.clickhouse.query_tagging import Feature, Product, QueryTags, get_query_tags, tag_queries
from posthog.cloud_utils import is_cloud, is_hobby
from posthog.errors import CH_TRANSIENT_ERRORS, CHQueryErrorUnknownTable
from posthog.exceptions import ClickHouseAtCapacity, QueryRanConcurrently
from posthog.exceptions_capture import capture_exception
from posthog.metrics import pushed_metrics_registry
from posthog.models.event.new_events_schema import events_read_table, use_new_events_schema
from posthog.person_db_router import PersonDBRouter
from posthog.ph_client import get_regional_ph_client
from posthog.redis import get_celery_broker_client, get_client
from posthog.scoping_audit import skip_team_scope_audit
from posthog.settings import CLICKHOUSE_CLUSTER
from posthog.tasks.utils import CeleryQueue, PushGatewayTask
from posthog.utils import get_instance_region, safe_cache_delete

logger = get_logger(__name__)

# Feature flag last_called_at sync metrics
FEATURE_FLAG_LAST_CALLED_AT_SYNC_LOCK_CONTENTION_COUNTER = Counter(
    "posthog_feature_flag_last_called_at_sync_lock_contentions_total",
    "Times feature flag last_called_at sync was skipped due to lock being held",
)

FEATURE_FLAG_LAST_CALLED_AT_SYNC_LIMIT_HIT_COUNTER = Counter(
    "posthog_feature_flag_last_called_at_sync_limit_reached_total",
    "Times the ClickHouse query result limit was reached during feature flag last_called_at sync",
)

FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_FAILURE_COUNTER = Counter(
    "posthog_feature_flag_last_called_at_sync_chunk_failures_total",
    "ClickHouse chunk queries that failed during feature flag last_called_at sync",
)

FEATURE_FLAG_LAST_CALLED_AT_SYNC_RETRY_RECOVERY_COUNTER = Counter(
    "posthog_feature_flag_last_called_at_sync_retry_recoveries_total",
    "Feature flag last_called_at sync runs that completed on a Celery retry after an earlier attempt failed",
)

# CH_TRANSIENT_ERRORS plus the desynced pooled socket, which the sync opts into here rather than in
# the shared tuple: the driver can read that unexpected packet after ClickHouse already ran the
# query, so a write caller retrying it would land the write twice. This task only reads from
# ClickHouse - it writes to Postgres from the merged results - so repeating the query is safe.
FEATURE_FLAG_SYNC_TRANSIENT_ERRORS = (*CH_TRANSIENT_ERRORS, UnknownPacketFromServerError)


STALE_QUEUED_TASK_RUN_SWEPT_COUNTER = Counter(
    "posthog_task_run_stale_queued_swept_total",
    "TaskRuns marked FAILED by the stale-queued cleanup sweep",
)

STALE_QUEUED_TASK_RUN_ERRORS_COUNTER = Counter(
    "posthog_task_run_stale_queued_errors_total",
    "Errors raised while marking a TaskRun FAILED in the stale-queued cleanup sweep",
)

ORPHANED_QUEUED_TASK_RUN_RECONCILED_COUNTER = Counter(
    "posthog_task_run_orphaned_queued_reconciled_total",
    "Orphaned QUEUED TaskRuns handled by the dispatch reconciler, by outcome",
    labelnames=["outcome"],
)

# Separate from the stale-queued counters above so the 24h sweep and the prewarmed fast-reap
# stay distinguishable in Prometheus (dashboards/alerts on the 24h sweep shouldn't absorb the
# prewarmed reap rate).
PREWARMED_QUEUED_TASK_RUN_SWEPT_COUNTER = Counter(
    "posthog_task_run_prewarmed_queued_swept_total",
    "Orphaned prewarmed TaskRuns marked FAILED by the prewarmed-queued cleanup sweep",
)

PREWARMED_QUEUED_TASK_RUN_ERRORS_COUNTER = Counter(
    "posthog_task_run_prewarmed_queued_errors_total",
    "Errors raised while marking an orphaned prewarmed TaskRun FAILED in the prewarmed-queued cleanup sweep",
)

PREWARMED_TERMINAL_TASK_SWEPT_COUNTER = Counter(
    "posthog_task_prewarmed_terminal_swept_total",
    "Empty tasks hidden after their unclaimed prewarmed run reached a terminal status",
)

PREWARMED_TERMINAL_TASK_ERRORS_COUNTER = Counter(
    "posthog_task_prewarmed_terminal_errors_total",
    "Errors raised while hiding empty tasks left by terminal unclaimed prewarmed runs",
)

STALE_LOCAL_QUEUED_TASK_RUN_COMPLETED_COUNTER = Counter(
    "posthog_task_run_stale_local_queued_completed_total",
    "Idle local (desktop-driven) TaskRuns quietly marked COMPLETED by the stale-queued cleanup sweep",
)

STALE_LOCAL_QUEUED_TASK_RUN_ERRORS_COUNTER = Counter(
    "posthog_task_run_stale_local_queued_errors_total",
    "Errors raised while marking an idle local TaskRun COMPLETED in the stale-queued cleanup sweep",
)


@shared_task(
    ignore_result=True,
    soft_time_limit=120,
    time_limit=150,
    autoretry_for=(Exception,),
    retry_backoff=True,
    max_retries=3,
)
@skip_team_scope_audit
def store_pinned_recording_metadata(team_id: int, session_ids: list[str]) -> None:
    """Store start_time and retention on pinned recordings so collection counts drop them once they expire."""
    from posthog.models import Team

    from products.session_replay.backend.facade import api as session_replay_api

    session_replay_api.store_pinned_recording_metadata(Team.objects.get(pk=team_id), session_ids)


@shared_task(ignore_result=True)
def delete_expired_exported_assets() -> None:
    from products.exports.backend.models.exported_asset import ExportedAsset

    ExportedAsset.delete_expired_assets()


@shared_task(ignore_result=True, soft_time_limit=300, time_limit=360)
def fail_stuck_video_exports() -> None:
    """Give up on video exports whose render workflow died without recording a reason.

    The workflow records its own failures, but not the ones where it never got to run: its execution
    timeout firing, a dispatch failure, a lost worker. Without this sweep those rows stay
    indistinguishable from a render still in progress.
    """
    from products.exports.backend.stuck_exports import fail_stuck_video_exports as run_sweep

    run_sweep()


@shared_task(ignore_result=True, soft_time_limit=300, time_limit=360)
@skip_team_scope_audit
def delete_scheduled_event_definitions() -> None:
    """Delete event definitions whose ingestion was stopped, once nothing can recreate them."""
    from posthog.tasks.event_definitions import delete_scheduled_event_definitions as run_sweep

    run_sweep()


@shared_task(ignore_result=True, soft_time_limit=300, time_limit=360)
@skip_team_scope_audit
def delete_expired_delegation_invites() -> None:
    """Delete delegation invites that have passed their expiry.

    The `pre_delete` receiver on OrganizationInvite handles un-suppressing onboarding
    for the delegator, so this runs the existing cancellation path without bespoke
    state-clearing logic here. Without this periodic sweep, natural expiry leaves
    delegators stranded on the "waiting for teammate" screen indefinitely.

    The sweep is bounded to a single batch per run; if more invites remain, the next
    scheduled run picks them up. Materializing ids first (rather than iterating a
    QuerySet while deleting from the same table) avoids server-side cursor invalidation
    on Postgres.
    """
    from posthog.constants import INVITE_DAYS_VALIDITY
    from posthog.models import OrganizationInvite

    BATCH_SIZE = 500

    cutoff = timezone.now() - datetime.timedelta(days=INVITE_DAYS_VALIDITY)
    expired_ids = list(
        OrganizationInvite.objects.filter(is_setup_delegation=True, created_at__lt=cutoff)
        .order_by("created_at")
        .values_list("id", flat=True)[:BATCH_SIZE]
    )
    swept = 0
    errors = 0
    # Per-row instance .delete() preserves ModelActivityMixin's "deleted" activity-log
    # signal, which bulk QuerySet .delete() bypasses. Wrap each delete so one concurrent
    # acceptance race (use() deleting the row first) can't break the entire sweep.
    for invite_id in expired_ids:
        invite = OrganizationInvite.objects.filter(pk=invite_id).first()
        if invite is None:
            continue
        try:
            invite.delete()
            swept += 1
        except Exception as exc:  # noqa: BLE001 - one invite must not block the sweep
            errors += 1
            capture_exception(exc)
    logger.info(
        "delete_expired_delegation_invites.sweep_done",
        candidates=len(expired_ids),
        swept=swept,
        errors=errors,
        batch_size=BATCH_SIZE,
    )


@shared_task(ignore_result=True, soft_time_limit=300, time_limit=360)
def kill_stale_queued_task_runs() -> None:
    """Terminalize TaskRuns stuck in QUEUED for >24h: cloud runs FAIL, local runs COMPLETE.

    A cloud TaskRun sits in QUEUED until the Temporal `process-task` workflow flips
    it to IN_PROGRESS. If that workflow never starts (worker down, schedule call
    failed), the row would otherwise stay QUEUED forever — so a stale cloud run is a
    genuine failure. A local (desktop-driven) run, by contrast, sits in QUEUED by
    design for its whole life: the desktop agent drives the session and never reports
    status, so an idle local run is a session that simply ended and finalizes as
    COMPLETED — quietly, with no push notification (see the environment discussion on
    `get_stale_queued_task_run_ids`). Failing local runs here used to flood users with
    bogus failures on runs that never ran in the cloud at all.

    Per-row finalizers (not bulk .update()) preserve publish_stream_state_event and
    the terminal analytics captures. Materializing ids first avoids server-side
    cursor invalidation while updating the same table; the inner refetch with
    status=QUEUED handles the race where a worker picks up the run between selection
    and update.

    Staleness is keyed primarily on `updated_at`, not `created_at`. `prepare_for_cloud_resume`
    re-queues an existing run (status=QUEUED, completed_at=None) without resetting
    `created_at`; using `created_at` would cause the cleanup to kill freshly
    re-queued long-lived runs. `updated_at` (auto_now=True) advances on every save,
    so a re-queued run won't appear in this candidate set until it has actually
    been QUEUED for the full STALE_AFTER window. `CREATED_HARD_CAP` is a backstop for a
    cloud run whose `updated_at` keeps being bumped while it stays QUEUED; the local
    sweep deliberately has no such backstop — a local run whose `updated_at` keeps
    advancing is a desktop session that is genuinely alive (the desktop PATCHes
    output/branch as it works) and must not be finalized under the user.
    """
    from products.tasks.backend.facade import api as tasks_facade

    BATCH_SIZE = 500
    STALE_AFTER = datetime.timedelta(hours=24)
    CREATED_HARD_CAP = datetime.timedelta(hours=48)
    # A live warm run self-terminates via the in-workflow WARM_IDLE_TIMEOUT (10m); one still QUEUED
    # past this window has no workflow behind it (dispatch lost) so there is nothing else to finalize
    # it. Kept comfortably above WARM_IDLE_TIMEOUT so a still-idling warm run is never killed early.
    PREWARMED_STALE_AFTER = datetime.timedelta(minutes=30)
    REASON = "Run was stuck in QUEUED state for over 24h and was killed by the cleanup job."
    PREWARMED_REASON = "Prewarmed run never started its workflow and was orphaned in QUEUED; reaped by the cleanup job."

    def _sweep_each(
        run_ids: list, finalize: Callable[[UUID], bool], swept_counter: Counter, errors_counter: Counter
    ) -> tuple[int, int]:
        swept = errors = 0
        for run_id in run_ids:
            try:
                # Finalizers refetch with status=QUEUED, handling the race where a worker
                # picked up the run between selection and update (returns False -> skip).
                if finalize(run_id):
                    swept += 1
                    swept_counter.inc()
            except Exception as exc:  # noqa: BLE001 - one run must not block the sweep
                errors += 1
                errors_counter.inc()
                capture_exception(exc)
        return swept, errors

    # Janitor sweep is intentionally cross-team — it runs without a team context.
    stale_ids = tasks_facade.get_stale_queued_task_run_ids(
        STALE_AFTER,
        BATCH_SIZE,
        created_hard_cap=CREATED_HARD_CAP,
        environment=tasks_facade.TaskRunEnvironment.CLOUD,
    )
    swept, errors = _sweep_each(
        stale_ids,
        lambda run_id: tasks_facade.fail_task_run(run_id, REASON, error_type="stale_queued_cleanup"),
        STALE_QUEUED_TASK_RUN_SWEPT_COUNTER,
        STALE_QUEUED_TASK_RUN_ERRORS_COUNTER,
    )

    # Idle local runs: complete quietly instead of failing (see docstring).
    local_ids = tasks_facade.get_stale_queued_task_run_ids(
        STALE_AFTER, BATCH_SIZE, environment=tasks_facade.TaskRunEnvironment.LOCAL
    )
    local_swept, local_errors = _sweep_each(
        local_ids,
        tasks_facade.complete_idle_local_task_run,
        STALE_LOCAL_QUEUED_TASK_RUN_COMPLETED_COUNTER,
        STALE_LOCAL_QUEUED_TASK_RUN_ERRORS_COUNTER,
    )

    # Fast-reap orphaned prewarmed runs so they don't ride QUEUED to the 24h sweep above.
    prewarmed_ids = tasks_facade.get_stale_prewarmed_queued_task_run_ids(PREWARMED_STALE_AFTER, BATCH_SIZE)
    prewarmed_swept, prewarmed_errors = _sweep_each(
        prewarmed_ids,
        lambda run_id: tasks_facade.fail_task_run(run_id, PREWARMED_REASON, error_type="stale_queued_cleanup"),
        PREWARMED_QUEUED_TASK_RUN_SWEPT_COUNTER,
        PREWARMED_QUEUED_TASK_RUN_ERRORS_COUNTER,
    )

    terminal_prewarmed_ids = tasks_facade.get_stale_terminal_prewarmed_task_run_ids(PREWARMED_STALE_AFTER, BATCH_SIZE)
    terminal_prewarmed_swept, terminal_prewarmed_errors = _sweep_each(
        terminal_prewarmed_ids,
        tasks_facade.soft_delete_unclaimed_prewarm_task,
        PREWARMED_TERMINAL_TASK_SWEPT_COUNTER,
        PREWARMED_TERMINAL_TASK_ERRORS_COUNTER,
    )

    saturated = (
        len(stale_ids) >= BATCH_SIZE
        or len(local_ids) >= BATCH_SIZE
        or len(prewarmed_ids) >= BATCH_SIZE
        or len(terminal_prewarmed_ids) >= BATCH_SIZE
    )
    log = logger.warning if saturated else logger.info
    log(
        "kill_stale_queued_task_runs.sweep_done",
        candidates=len(stale_ids),
        swept=swept,
        errors=errors,
        local_candidates=len(local_ids),
        local_completed=local_swept,
        local_errors=local_errors,
        prewarmed_candidates=len(prewarmed_ids),
        prewarmed_swept=prewarmed_swept,
        prewarmed_errors=prewarmed_errors,
        terminal_prewarmed_candidates=len(terminal_prewarmed_ids),
        terminal_prewarmed_swept=terminal_prewarmed_swept,
        terminal_prewarmed_errors=terminal_prewarmed_errors,
        batch_size=BATCH_SIZE,
        saturated=saturated,
    )


@shared_task(ignore_result=True, soft_time_limit=110, time_limit=170)
def redispatch_orphaned_queued_task_runs() -> None:
    """Re-dispatch TaskRuns stranded in QUEUED because their create-time workflow dispatch was lost.

    ``Task.create_and_run`` starts the Temporal ``process-task`` workflow from a
    ``transaction.on_commit`` callback. If that callback never fires (the web process is recycled
    in the commit->callback window, or an earlier on_commit hook raises and Django skips the rest),
    the run stays QUEUED with no workflow — invisible to the workflow-start metrics — until the 24h
    killer marks it FAILED. This sweep recovers those runs in minutes instead: it re-dispatches every
    run QUEUED past a short grace window, reading the persisted dispatch params off the row. Prewarmed
    runs are left alone (``redispatch_task_run`` skips them) — the prewarmed reaper owns them.

    Recovery is idempotent and safe: ``ALLOW_DUPLICATE_FAILED_ONLY`` starts a workflow only when none
    is live, so a run whose workflow already exists (slow queue, row not yet flipped to IN_PROGRESS)
    is skipped rather than double-run. The reconciler never fails a run — the killer stays the only
    terminal path — so a transient Temporal error simply retries next sweep.
    """
    from products.tasks.backend.facade import api as tasks_facade

    BATCH_SIZE = 500
    # Grace window: normal dispatch flips QUEUED->IN_PROGRESS in well under a second, so a run still
    # QUEUED after this almost certainly lost its callback. Anything already dispatched is skipped by
    # the reuse policy regardless, so the window only bounds churn, not correctness.
    RECONCILE_AFTER = datetime.timedelta(minutes=5)

    # Janitor sweep is intentionally cross-team — it runs without a team context.
    # Cloud only: local (desktop) runs idle in QUEUED by design while the desktop agent drives
    # them; cloud-dispatching one hijacks the live session and eventually marks it failed.
    candidate_ids = tasks_facade.get_stale_queued_task_run_ids(
        RECONCILE_AFTER,
        BATCH_SIZE,
        environment=tasks_facade.TaskRunEnvironment.CLOUD,
        exclude_covered_dispatches=True,
    )
    saturated = len(candidate_ids) >= BATCH_SIZE
    candidate_ids = tasks_facade.filter_uncovered_workflow_dispatch_run_ids(candidate_ids)
    outcomes: dict[str, int] = {}
    for run_id in candidate_ids:
        try:
            outcome = tasks_facade.redispatch_task_run(run_id)
        except Exception as exc:  # noqa: BLE001 - one run must not block the sweep
            outcome = "error"
            capture_exception(exc)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        ORPHANED_QUEUED_TASK_RUN_RECONCILED_COUNTER.labels(outcome=outcome).inc()

    log = logger.warning if saturated else logger.info
    log(
        "redispatch_orphaned_queued_task_runs.sweep_done",
        candidates=len(candidate_ids),
        recovered=outcomes.get("recovered", 0),
        already_running=outcomes.get("already_running", 0),
        left_queue=outcomes.get("left_queue", 0),
        skipped_local=outcomes.get("skipped_local", 0),
        errors=outcomes.get("error", 0),
        batch_size=BATCH_SIZE,
        saturated=saturated,
    )

    tasks_facade.maintain_workflow_dispatch_outbox()


@shared_task(ignore_result=True)
@skip_team_scope_audit
def clear_expired_sessions() -> None:
    from posthog.session.models import Session

    deleted_count, _ = Session.objects.filter(expire_date__lt=timezone.now()).delete()

    with pushed_metrics_registry("celery_clear_expired_sessions") as registry:
        Gauge(
            "posthog_celery_clear_expired_sessions_deleted_count",
            "Number of expired Django sessions deleted",
            registry=registry,
        ).set(deleted_count)


@shared_task(ignore_result=True)
def redis_heartbeat() -> None:
    get_client().set("POSTHOG_HEARTBEAT", int(time.time()))


def _process_query_task_failure(
    self: Any, exc: Exception, task_id: str, args: tuple[Any, ...], kwargs: dict[str, Any], einfo: Any
) -> None:
    # Transient errors (capacity/concurrency) clear the stored completion flags so each
    # retry re-runs the query. Once Celery gives up, mark the status errored here so
    # clients don't poll a forever-pending status until it expires.
    from posthog.clickhouse.client.execute_async import QueryNotFoundError, QueryStatusManager

    bound = dict(zip(("team_id", "user_id", "query_id"), args))
    bound.update(kwargs)
    team_id = bound.get("team_id")
    query_id = bound.get("query_id")
    if team_id is None or query_id is None:
        return

    manager = QueryStatusManager(query_id, team_id)
    try:
        query_status = manager.get_query_status()
    except QueryNotFoundError:
        return

    query_status.complete = True
    query_status.error = True
    if isinstance(exc, APIException):
        # User-safe message (e.g. ClickHouseAtCapacity's "try again later" copy)
        query_status.error_message = str(exc.detail)
        codes = exc.get_codes()
        if isinstance(codes, str):
            query_status.error_code = codes
    elif isinstance(exc, ConcurrencyLimitExceeded):
        query_status.error_code = ClickHouseAtCapacity.default_code
    query_status.end_time = datetime.datetime.now(datetime.UTC)
    manager.store_query_status(query_status)


@shared_task(
    bind=True,
    ignore_result=True,
    queue=CeleryQueue.ANALYTICS_QUERIES.value,
    acks_late=True,
    autoretry_for=(
        # Important: Only retry for things that might be okay on the next try
        ConcurrencyLimitExceeded,
        QueryRanConcurrently,
    ),
    on_failure=_process_query_task_failure,
    retry_backoff=1,
    retry_backoff_max=10,
    max_retries=10,
    expires=60 * 10,  # Do not run queries that got stuck for more than this
    reject_on_worker_lost=True,
    track_started=True,
)
@limit_concurrency(150, limit_name="global")  # Do not go above what CH can handle (max_concurrent_queries)
@limit_concurrency(
    10,
    key=lambda *args, **kwargs: kwargs.get("team_id") or args[1],
    limit_name="per_team",
)  # Do not run too many queries at once for the same team
def process_query_task(
    self: Task,
    team_id: int,
    user_id: Optional[int],
    query_id: str,
    query_json: dict,
    query_tags: dict,
    is_query_service: bool,
    limit_context: Optional[LimitContext] = None,
    analytics_props: Optional["AnalyticsProps"] = None,
    sharing_configuration_id: Optional[int] = None,
    staff_rights_withheld: bool = False,
) -> None:
    """
    Kick off query
    Once complete save results to redis
    """
    from posthog.clickhouse.client import execute_process_query

    existing_query_tags = get_query_tags()
    # A web pod on a newer release can send tags this worker's QueryTags doesn't know yet; drop them.
    known_query_tags = {key: value for key, value in query_tags.items() if key in QueryTags.model_fields}
    all_query_tags = {**known_query_tags, **existing_query_tags.model_dump(exclude_unset=True)}
    tag_queries(**all_query_tags)

    if is_query_service:
        tag_queries(chargeable=1)

    try:
        execute_process_query(
            team_id=team_id,
            user_id=user_id,
            query_id=query_id,
            query_json=query_json,
            limit_context=limit_context,
            is_query_service=is_query_service,
            analytics_props=analytics_props,
            sharing_configuration_id=sharing_configuration_id,
            staff_rights_withheld=staff_rights_withheld,
        )
    except ClickHouseAtCapacity as exc:
        # A remote capacity failure can arrive after other shards have done expensive work.
        if self.request.retries >= 4:
            raise
        raise self.retry(exc=exc, countdown=exc.wait)


@shared_task(ignore_result=True)
def pg_table_cache_hit_rate() -> None:
    from statshog.defaults.django import statsd

    with connection.cursor() as cursor:
        try:
            cursor.execute(
                """
                SELECT
                 relname as table_name,
                 sum(heap_blks_hit) / nullif(sum(heap_blks_hit) + sum(heap_blks_read),0) * 100 AS ratio
                FROM pg_statio_user_tables
                GROUP BY relname
                ORDER BY ratio ASC
            """
            )
            tables = cursor.fetchall()
            with pushed_metrics_registry("celery_pg_table_cache_hit_rate") as registry:
                hit_rate_gauge = Gauge(
                    "posthog_celery_pg_table_cache_hit_rate",
                    "Postgres query cache hit rate per table.",
                    labelnames=["table_name"],
                    registry=registry,
                )
                for row in tables:
                    hit_rate_gauge.labels(table_name=row[0]).set(float(row[1]))
                    statsd.gauge("pg_table_cache_hit_rate", float(row[1]), tags={"table": row[0]})
        except:
            # if this doesn't work keep going
            pass


@shared_task(ignore_result=True)
def pg_plugin_server_query_timing() -> None:
    from statshog.defaults.django import statsd

    with connection.cursor() as cursor:
        try:
            cursor.execute(
                """
                SELECT
                    substring(query from 'plugin-server:(\\w+)') AS query_type,
                    total_time as total_time,
                    (total_time / calls) as avg_time,
                    min_time,
                    max_time,
                    stddev_time,
                    calls,
                    rows as rows_read_or_affected
                FROM pg_stat_statements
                WHERE query LIKE '%%plugin-server%%'
                ORDER BY total_time DESC
                LIMIT 50
                """
            )

            for row in cursor.fetchall():
                row_dictionary = {column.name: value for column, value in zip(cursor.description, row)}

                for key, value in row_dictionary.items():
                    if key == "query_type":
                        continue
                    statsd.gauge(
                        f"pg_plugin_server_query_{key}",
                        value,
                        tags={"query_type": row_dictionary["query_type"]},
                    )
        except:
            # if this doesn't work keep going
            pass


CLICKHOUSE_TABLES = [
    "sharded_events",
    "person",
    "person_distinct_id2",
    "sharded_session_replay_events",
    "log_entries",
]

HEARTBEAT_EVENT_TO_INGESTION_LAG_METRIC = {"$heartbeat": "ingestion_api"}


@shared_task(ignore_result=True)
@skip_team_scope_audit
def ingestion_lag() -> None:
    from statshog.defaults.django import statsd

    from posthog.clickhouse.client import sync_execute
    from posthog.models.team.team import Team

    query = f"""
    SELECT event, date_diff('second', max(timestamp), now())
    FROM {events_read_table(use_new_events_schema(None))}
    WHERE team_id IN %(team_ids)s
        AND event IN %(events)s
        AND timestamp > now() - interval 72 hours AND timestamp < now() + toIntervalMinute(3)
    GROUP BY event
    """

    team_ids = settings.INGESTION_LAG_METRIC_TEAM_IDS

    try:
        tag_queries(name="ingestion_lag")
        results = sync_execute(
            query,
            {
                "team_ids": team_ids,
                "events": list(HEARTBEAT_EVENT_TO_INGESTION_LAG_METRIC.keys()),
            },
        )
        with pushed_metrics_registry("celery_ingestion_lag") as registry:
            lag_gauge = Gauge(
                "posthog_celery_observed_ingestion_lag_seconds",
                "End-to-end ingestion lag observed through several scenarios. Can be overestimated by up to 60 seconds.",
                labelnames=["scenario"],
                registry=registry,
            )
            for event, lag in results:
                metric = HEARTBEAT_EVENT_TO_INGESTION_LAG_METRIC[event]
                statsd.gauge(f"posthog_celery_{metric}_lag_seconds_rough_minute_precision", lag)
                lag_gauge.labels(scenario=metric).set(lag)
    except:
        pass

    for team in Team.objects.filter(pk__in=team_ids):
        requests.post(
            settings.SITE_URL + "/e",
            json={
                "event": "$heartbeat",
                "distinct_id": "posthog-celery-heartbeat",
                "token": team.api_token,
                "properties": {"$timestamp": timezone.now().isoformat()},
            },
        )


KNOWN_CELERY_TASK_IDENTIFIERS = {
    "pluginJob",
    "runEveryHour",
    "runEveryMinute",
    "runEveryDay",
}


@shared_task(ignore_result=True)
def clickhouse_row_count() -> None:
    from statshog.defaults.django import statsd

    from posthog.clickhouse.client import sync_execute

    with pushed_metrics_registry("celery_clickhouse_row_count") as registry:
        row_count_gauge = Gauge(
            "posthog_celery_clickhouse_table_row_count",
            "Number of rows per ClickHouse table.",
            labelnames=["table_name"],
            registry=registry,
        )
        for table in CLICKHOUSE_TABLES:
            try:
                QUERY = """SELECT sum(rows) rows from system.parts
                       WHERE table = '{table}' and active;"""
                query = QUERY.format(table=table)
                rows = sync_execute(query)[0][0]
                row_count_gauge.labels(table_name=table).set(rows)
                statsd.gauge(
                    f"posthog_celery_clickhouse_table_row_count",
                    rows,
                    tags={"table": table},
                )
            except:
                pass


@shared_task(ignore_result=True)
def clickhouse_errors_count() -> None:
    """
    This task is used to track the recency of errors in ClickHouse.
    We can use this to alert on errors that are consistently being generated recently
    999 - KEEPER_EXCEPTION
    225 - NO_ZOOKEEPER
    242 - TABLE_IS_READ_ONLY
    """
    from posthog.clickhouse.client import sync_execute

    QUERY = """
        select
            getMacro('replica') replica,
            getMacro('shard') shard,
            name,
            value as errors,
            dateDiff('minute', last_error_time, now()) minutes_ago
        from clusterAllReplicas(%(cluster)s, system.errors)
        where code in (999, 225, 242)
        order by minutes_ago
    """
    params = {
        "cluster": CLICKHOUSE_CLUSTER,
    }
    rows = sync_execute(QUERY, params)
    with pushed_metrics_registry("celery_clickhouse_errors") as registry:
        errors_gauge = Gauge(
            "posthog_celery_clickhouse_errors",
            "Age of the latest error per ClickHouse errors table.",
            registry=registry,
            labelnames=["replica", "shard", "name"],
        )
        if isinstance(rows, list):
            for replica, shard, name, _, minutes_ago in rows:
                errors_gauge.labels(replica=replica, shard=shard, name=name).set(minutes_ago)


@shared_task(ignore_result=True)
def clickhouse_part_count() -> None:
    from statshog.defaults.django import statsd

    from posthog.clickhouse.client import sync_execute

    QUERY = """
        SELECT table, count(1) freq
        FROM system.parts
        WHERE active
        GROUP BY table
        ORDER BY freq DESC;
    """
    rows = sync_execute(QUERY)

    with pushed_metrics_registry("celery_clickhouse_part_count") as registry:
        parts_count_gauge = Gauge(
            "posthog_celery_clickhouse_table_parts_count",
            "Number of parts per ClickHouse table.",
            labelnames=["table"],
            registry=registry,
        )
        for table, parts in rows:
            parts_count_gauge.labels(table=table).set(parts)
            statsd.gauge(
                f"posthog_celery_clickhouse_table_parts_count",
                parts,
                tags={"table": table},
            )


@shared_task(ignore_result=True)
def clickhouse_mutation_count() -> None:
    from statshog.defaults.django import statsd

    from posthog.clickhouse.client import sync_execute

    QUERY = """
        SELECT
            table,
            count(1) AS freq
        FROM system.mutations
        WHERE is_done = 0
        GROUP BY table
        ORDER BY freq DESC
    """
    rows = sync_execute(QUERY)

    with pushed_metrics_registry("celery_clickhouse_mutation_count") as registry:
        mutations_count_gauge = Gauge(
            "posthog_celery_clickhouse_table_mutations_count",
            "Number of mutations per ClickHouse table.",
            labelnames=["table"],
            registry=registry,
        )
    for table, muts in rows:
        mutations_count_gauge.labels(table=table).set(muts)
        statsd.gauge(
            f"posthog_celery_clickhouse_table_mutations_count",
            muts,
            tags={"table": table},
        )


@shared_task(ignore_result=True)
def clickhouse_clear_removed_data() -> None:
    from posthog.models.async_deletion.celery_fallback import CELERY_SWEEP_MAX_COHORTS, celery_sweeps_enabled
    from posthog.models.async_deletion.delete_cohorts import sweep_cohort_deletions

    # Also guarded at registration; this covers a stale beat schedule or a hand-run task.
    if not celery_sweeps_enabled():
        return
    sweep_cohort_deletions(max_cohorts=CELERY_SWEEP_MAX_COHORTS)


@shared_task(ignore_result=True)
def clear_clickhouse_deleted_person() -> None:
    from posthog.models.async_deletion.celery_fallback import celery_sweeps_enabled
    from posthog.models.async_deletion.delete_person import remove_deleted_person_data

    if not celery_sweeps_enabled():
        return
    remove_deleted_person_data()


@shared_task(ignore_result=True, queue=CeleryQueue.STATS.value)
def redis_celery_queue_depth() -> None:
    try:
        with pushed_metrics_registry("redis_celery_queue_depth_registry") as registry:
            celery_task_queue_depth_gauge = Gauge(
                "posthog_celery_queue_depth",
                "We use this to monitor the depth of the celery queue.",
                registry=registry,
                labelnames=["queue_name"],
            )

            for queue in CeleryQueue:
                llen = get_celery_broker_client().llen(queue.value)
                celery_task_queue_depth_gauge.labels(queue_name=queue.value).set(llen)

    except:
        # if we can't generate the metric don't complain about it.
        return


_TASKS_RUN_OPEN_STATUSES = ("not_started", "queued", "in_progress")
_TASKS_RUN_AGE_STATUSES = ("queued", "in_progress")
_TASKS_RUN_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


@shared_task(ignore_result=True, queue=CeleryQueue.STATS.value)
@skip_team_scope_audit
def capture_task_run_state_metrics() -> None:
    """Emit gauges describing the current state of the Tasks product's TaskRun table"""
    from products.tasks.backend.facade import api as tasks_facade

    try:
        with pushed_metrics_registry("tasks_run_state") as registry:
            # NOTE: the label is named `run_environment` (not `environment`) to avoid collision with the
            # deployment-environment label applied by the pushgateway scrape target, which would otherwise
            # clobber the TaskRun.Environment value on ingest.
            runs_in_status_gauge = Gauge(
                "posthog_tasks_runs_in_status",
                "Number of open TaskRun rows by status, origin_product, and run_environment.",
                registry=registry,
                labelnames=["status", "origin_product", "run_environment"],
            )
            oldest_age_gauge = Gauge(
                "posthog_tasks_oldest_open_run_age_seconds",
                "Age (seconds) of the oldest TaskRun still in a given non-terminal status, by origin_product and "
                "run_environment. For `queued` this is time spent waiting in the queue, so a re-queued run counts "
                "from its re-queue rather than from row creation.",
                registry=registry,
                labelnames=["status", "origin_product", "run_environment"],
            )
            runs_created_1h_gauge = Gauge(
                "posthog_tasks_runs_created_1h",
                "Number of TaskRun rows created in the last hour, by origin_product and run_environment.",
                registry=registry,
                labelnames=["origin_product", "run_environment"],
            )
            runs_terminal_1h_gauge = Gauge(
                "posthog_tasks_runs_terminal_1h",
                "Number of TaskRun rows that reached a terminal status in the last hour, by status, origin_product, and run_environment.",
                registry=registry,
                labelnames=["status", "origin_product", "run_environment"],
            )

            # Terminal runs count by completed_at, falling back to updated_at where FAILED/CANCELLED paths leave it null.
            metrics = tasks_facade.collect_task_run_state_metrics(
                open_statuses=_TASKS_RUN_OPEN_STATUSES,
                age_statuses=_TASKS_RUN_AGE_STATUSES,
                terminal_statuses=_TASKS_RUN_TERMINAL_STATUSES,
                window_seconds=int(datetime.timedelta(hours=1).total_seconds()),
            )
            for row in metrics.runs_in_status:
                runs_in_status_gauge.labels(
                    status=row.status,
                    origin_product=row.origin_product,
                    run_environment=row.environment,
                ).set(row.value)

            for row in metrics.oldest_open_age_seconds:
                oldest_age_gauge.labels(
                    status=row.status,
                    origin_product=row.origin_product,
                    run_environment=row.environment,
                ).set(row.value)

            for row in metrics.created_recently:
                runs_created_1h_gauge.labels(
                    origin_product=row.origin_product,
                    run_environment=row.environment,
                ).set(row.value)

            for row in metrics.terminal_recently:
                runs_terminal_1h_gauge.labels(
                    status=row.status,
                    origin_product=row.origin_product,
                    run_environment=row.environment,
                ).set(row.value)

    except ProgrammingError as err:
        # The tasks-product table isn't present in every environment/database. When the migration
        # hasn't been applied the COUNT query raises UndefinedTable — a benign, expected condition,
        # not an error worth reporting every minute.
        logger.debug("capture_task_run_state_metrics_missing_table", exception=err)
    except OperationalError as err:
        # Transient Postgres connection blips (connection-acquisition timeouts, dropped connections)
        # on this every-60s gauge task are infra noise, not a real failure — demote to a warning so a
        # momentary DB hiccup doesn't masquerade as a genuine error in error tracking.
        logger.warning("capture_task_run_state_metrics_transient_db_error", exception=err)
    except Exception as err:
        logger.exception("capture_task_run_state_metrics", exception=err)
        capture_exception(err)


@shared_task(ignore_result=True, queue=CeleryQueue.STATS.value)
@skip_team_scope_audit
def capture_task_status_shadow_metrics() -> None:
    from products.tasks.backend.facade import api as tasks_facade

    try:
        with pushed_metrics_registry("tasks_status_shadow") as registry:
            mismatches_gauge = Gauge(
                "posthog_tasks_status_shadow_mismatches",
                "Tasks whose stored status differs from the status derived from their latest run.",
                registry=registry,
                labelnames=["stored_status", "derived_status"],
            )
            for row in tasks_facade.collect_task_status_mismatches():
                mismatches_gauge.labels(stored_status=row.stored_status, derived_status=row.derived_status).set(
                    row.count
                )
            repaired_gauge = Gauge(
                "posthog_tasks_status_shadow_repaired",
                "Tasks whose stored status was repaired from their latest run in the last pass.",
                registry=registry,
                labelnames=["stored_status", "derived_status"],
            )
            for row in tasks_facade.repair_task_status_mismatches():
                repaired_gauge.labels(stored_status=row.stored_status, derived_status=row.derived_status).set(row.count)
            stale_runs_gauge = Gauge(
                "posthog_tasks_stale_live_runs",
                "Live task runs that went quiet for longer than their idle timeout allows, by the rule that finds them.",
                registry=registry,
                labelnames=["profile", "run_environment", "rule"],
            )
            for stale in tasks_facade.collect_stale_live_task_runs():
                stale_runs_gauge.labels(
                    profile=stale.profile, run_environment=stale.run_environment, rule=stale.rule
                ).set(stale.count)
            swept_runs_gauge = Gauge(
                "posthog_tasks_stale_live_runs_swept",
                "Live task runs the stale sweep ended in the last pass because they went quiet.",
                registry=registry,
                labelnames=["profile"],
            )
            for swept in tasks_facade.sweep_stale_live_task_runs():
                swept_runs_gauge.labels(profile=swept.profile).set(swept.count)
            fenced_tokens_gauge = Gauge(
                "posthog_tasks_ended_run_gateway_tokens",
                "Gateway tokens of ended task runs that the last pass revoked.",
                registry=registry,
                labelnames=["profile"],
            )
            for fenced in tasks_facade.fence_ended_task_runs():
                fenced_tokens_gauge.labels(profile=fenced.profile).set(fenced.count)
    except OperationalError as err:
        logger.warning("capture_task_status_shadow_metrics_transient_db_error", exception=err)
    except Exception as err:
        logger.exception("capture_task_status_shadow_metrics", exception=err)
        capture_exception(err)


@shared_task(ignore_result=True)
def update_event_partitions() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "DO $$ BEGIN IF (SELECT exists(select * from pg_proc where proname = 'update_partitions')) THEN PERFORM update_partitions(); END IF; END $$"
        )


@shared_task(ignore_result=True)
@skip_team_scope_audit
def clean_stale_partials() -> None:
    """Clean stale (meaning older than 7 days) partial social auth sessions."""
    from social_django.models import Partial

    Partial.objects.filter(timestamp__lt=timezone.now() - datetime.timedelta(7)).delete()


@shared_task(ignore_result=True)
def calculate_cohort(parallel_count: int) -> None:
    from posthog.tasks.calculate_cohort import enqueue_cohorts_to_calculate, reset_stuck_cohorts

    enqueue_cohorts_to_calculate(parallel_count)
    reset_stuck_cohorts()


class Polling:
    _SINGLETON_REDIS_KEY = "POLL_QUERY_PERFORMANCE_SINGLETON_REDIS_KEY"
    NANOSECONDS_IN_SECOND = int(1e9)
    TIME_BETWEEN_RUNS_SECONDS = 2
    # Hobby only needs the query heartbeat, which lives QueryStatusManager.HEARTBEAT_TTL_SECONDS, not second-by-second progress.
    # Stays below ASSUME_TASK_DEAD_SECONDS, or start_poll_query_performance would restart a healthy loop.
    HOBBY_TIME_BETWEEN_RUNS_SECONDS = 10
    SOFT_TIME_LIMIT_SECONDS = 10
    HARD_TIME_LIMIT_SECONDS = 12
    ASSUME_TASK_DEAD_SECONDS = 14  # the time after which we start a new task

    TIME_BETWEEN_RUNS_NANOSECONDS = NANOSECONDS_IN_SECOND * TIME_BETWEEN_RUNS_SECONDS
    HOBBY_TIME_BETWEEN_RUNS_NANOSECONDS = NANOSECONDS_IN_SECOND * HOBBY_TIME_BETWEEN_RUNS_SECONDS
    ASSUME_TASK_DEAD_NANOSECONDS = NANOSECONDS_IN_SECOND * ASSUME_TASK_DEAD_SECONDS

    @staticmethod
    def _encode_redis_key(time_ns: int) -> bytes:
        return time_ns.to_bytes(8, "big")

    @staticmethod
    def _decode_redis_key(time_ns: bytes | None) -> int:
        return 0 if time_ns is None else int.from_bytes(time_ns, "big")

    @staticmethod
    def set_last_run_time(client: Redis, time_ns: int) -> None:
        client.set(Polling._SINGLETON_REDIS_KEY, Polling._encode_redis_key(time_ns))

    @staticmethod
    def get_last_run_time(client: Redis) -> int:
        return Polling._decode_redis_key(client.get(Polling._SINGLETON_REDIS_KEY))


@shared_task(
    ignore_result=True,
    max_retries=0,
    soft_time_limit=Polling.SOFT_TIME_LIMIT_SECONDS,
    time_limit=Polling.HARD_TIME_LIMIT_SECONDS,
)
def poll_query_performance(last_known_run_time_ns: int) -> None:
    time_between_runs_ns = (
        Polling.HOBBY_TIME_BETWEEN_RUNS_NANOSECONDS if is_hobby() else Polling.TIME_BETWEEN_RUNS_NANOSECONDS
    )
    start_time_ns = time.time_ns()

    try:
        redis_client = get_client()
        if Polling.get_last_run_time(redis_client) != last_known_run_time_ns:
            logger.error("Poll query performance task terminating: another poller is running")
            return
        Polling.set_last_run_time(redis_client, start_time_ns)
        from posthog.tasks.poll_query_performance import poll_query_performance as poll_query_performance_nontask

        poll_query_performance_nontask()
    except Exception as e:
        logger.exception("Poll query performance failed", error=e)

    elapsed_ns = time.time_ns() - start_time_ns
    if elapsed_ns > time_between_runs_ns:
        # right again right away if more than time_between_runs has elapsed
        poll_query_performance.delay(start_time_ns)
    else:
        # delay until time_between_runs has elapsed
        poll_query_performance.apply_async(
            args=[start_time_ns],
            countdown=((time_between_runs_ns - elapsed_ns) / Polling.NANOSECONDS_IN_SECOND),
        )


@shared_task(ignore_result=True, max_retries=1)
def start_poll_query_performance() -> None:
    redis_client = get_client()
    last_run_start_time_ns = Polling.get_last_run_time(redis_client)
    now_ns: int = time.time_ns()
    try:
        # The key should never be in the future
        # If the key is in the future or more than 15 seconds in the past, start a worker
        if last_run_start_time_ns > now_ns + Polling.TIME_BETWEEN_RUNS_NANOSECONDS:
            logger.error("Restarting poll query performance because key is in future")
            poll_query_performance.delay(last_run_start_time_ns)
        elif now_ns - last_run_start_time_ns > Polling.ASSUME_TASK_DEAD_NANOSECONDS:
            logger.error("Restarting poll query performance because of a long delay")
            poll_query_performance.delay(last_run_start_time_ns)

    except Exception as e:
        logger.exception("Restarting poll query performance because of an error", error=e)
        poll_query_performance.delay(last_run_start_time_ns)


@shared_task(ignore_result=True)
def process_scheduled_changes() -> None:
    from posthog.tasks.process_scheduled_changes import process_scheduled_changes

    process_scheduled_changes()


@shared_task(ignore_result=True)
def calculate_decide_usage() -> None:
    from products.feature_flags.backend.flag_analytics import (
        capture_usage_for_all_teams as capture_decide_usage_for_all_teams,
    )

    ph_client = get_regional_ph_client()

    if ph_client:
        try:
            capture_decide_usage_for_all_teams(ph_client)
        finally:
            ph_client.shutdown()


@shared_task(ignore_result=True)
def find_flags_with_enriched_analytics() -> None:
    from datetime import datetime, timedelta

    from products.feature_flags.backend.flag_analytics import find_flags_with_enriched_analytics

    end = datetime.now()
    begin = end - timedelta(hours=12)

    try:
        find_flags_with_enriched_analytics(begin, end)
    except CHQueryErrorUnknownTable as e:
        # Expected on self-hosted instances with an incomplete ClickHouse schema (e.g. missing
        # migrations) - not worth capturing as an exception, just skip this run.
        logger.warning("Find flags with enriched analytics skipped, table missing", error=e)
    except Exception as e:
        logger.exception("Find flags with enriched analytics failed", error=e)
        capture_exception(
            e, additional_properties={"feature": "feature_flags", "task": "find_flags_with_enriched_analytics"}
        )


@shared_task(ignore_result=True)
def demo_reset_master_team() -> None:
    from posthog.tasks.demo_reset_master_team import demo_reset_master_team

    if is_cloud() or settings.DEMO:
        demo_reset_master_team()


@shared_task(ignore_result=True)
def sync_all_organization_available_product_features() -> None:
    from posthog.tasks.sync_all_organization_available_product_features import (
        sync_all_organization_available_product_features,
    )

    sync_all_organization_available_product_features()


@shared_task(ignore_result=True, autoretry_for=(Exception,), retry_backoff=30, retry_backoff_max=600, max_retries=5)
def report_upcoming_events_deletions() -> None:
    from posthog.models.events_plan_deletion import report_upcoming_deletions

    report_upcoming_deletions()


@shared_task(ignore_result=True, autoretry_for=(Exception,), retry_backoff=30, retry_backoff_max=600, max_retries=5)
def report_events_retention_shortened(organization_id: str, notice: dict[str, object]) -> None:
    from posthog.models.events_plan_deletion import report_retention_shortened

    report_retention_shortened(UUID(organization_id), notice)


@shared_task(ignore_result=True)
def stop_surveys_reached_target() -> None:
    from posthog.tasks.stop_surveys_reached_target import stop_surveys_reached_target

    stop_surveys_reached_target()


@shared_task(ignore_result=True)
def update_survey_iteration() -> None:
    from posthog.tasks.update_survey_iteration import update_survey_iteration

    update_survey_iteration()


@shared_task(ignore_result=True)
def update_survey_adaptive_sampling() -> None:
    from posthog.tasks.update_survey_adaptive_sampling import update_survey_adaptive_sampling

    update_survey_adaptive_sampling()


def recompute_materialized_columns_enabled() -> bool:
    from posthog.models.instance_setting import get_instance_setting

    if get_instance_setting("MATERIALIZED_COLUMNS_ENABLED") and get_instance_setting(
        "COMPUTE_MATERIALIZED_COLUMNS_ENABLED"
    ):
        return True
    return False


@shared_task(ignore_result=True)
def clickhouse_materialize_columns() -> None:
    if recompute_materialized_columns_enabled():
        try:
            from ee.clickhouse.materialized_columns.analyze import materialize_properties_task
        except ImportError:
            pass
        else:
            materialize_properties_task()


@shared_task(ignore_result=True, queue=CeleryQueue.USAGE_REPORTS.value)
def send_org_usage_reports(organization_ids: list[str] | None = None) -> None:
    from posthog.tasks.usage_report import send_all_org_usage_reports

    send_all_org_usage_reports.delay(organization_ids=organization_ids)


@shared_task(ignore_result=True, queue=CeleryQueue.USAGE_REPORTS.value)
def send_delayed_org_usage_reports() -> None:
    region = get_instance_region()
    if region not in ("US", "EU"):
        return

    payload = posthoganalytics.get_feature_flag_payload(
        "delayed-usage-report-orgs",
        "internal_billing_events",
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )
    if payload is None:
        return
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            logger.warning("Invalid delayed usage report flag payload", region=region)
            return
    if not isinstance(payload, dict):
        logger.warning("Invalid delayed usage report flag payload", region=region)
        return

    organization_ids = payload.get(region, [])
    if not isinstance(organization_ids, list) or any(
        not isinstance(organization_id, str) or not organization_id.strip() for organization_id in organization_ids
    ):
        logger.warning("Invalid delayed usage report organization list", region=region)
        return
    # An empty filter makes the reporting worker process every organization.
    if not organization_ids:
        return

    send_org_usage_reports(organization_ids=organization_ids)


def ensure_not_persons_db_model(model: type[Model]) -> None:
    # Hobby keeps persons-database tables in the main database, where a raw delete would skip personhog
    # and leave the ClickHouse rows live.
    if PersonDBRouter().is_persons_model(model._meta.app_label, model._meta.model_name):
        raise ValueError(
            f"{model._meta.label} lives in the persons database. Use the person, group or team delete flows instead."
        )


@shared_task(ignore_result=True, queue=CeleryQueue.LONG_RUNNING.value)
def background_delete_model_task(
    model_name: str, team_id: int, batch_size: int = 10000, records_to_delete: int | None = None
) -> None:
    """
    Background task to delete records from a model in batches.

    Args:
        model_name: Django model name in format 'app_label.model_name'
        team_id: Team ID to filter records for deletion
        batch_size: Number of records to delete per batch
        records_to_delete: Maximum number of records to delete (None means delete all)
    """
    import logging

    from django.apps import apps

    import structlog

    logger = structlog.get_logger(__name__)
    logging.getLogger(__name__).setLevel(logging.INFO)

    try:
        # Parse model name
        app_label, model_label = model_name.split(".")
        model = apps.get_model(app_label, model_label)
        ensure_not_persons_db_model(model)

        # Determine team field name
        team_field = "team_id" if hasattr(model, "team_id") else "team"

        # Get total count for logging - use raw SQL for better performance
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) FROM {model._meta.db_table} WHERE {team_field} = %s", [team_id])
            total_count = cursor.fetchone()[0]
        logger.info(f"Starting background deletion for {model_name}, team_id={team_id}, total={total_count}")

        # Determine how many records to actually delete
        if records_to_delete is not None:
            records_to_delete = min(records_to_delete, total_count)
            logger.info(f"Will delete up to {records_to_delete} records due to records_to_delete limit")
        else:
            records_to_delete = total_count

        # At this point, records_to_delete is guaranteed to be an int
        records_to_delete_int: int = records_to_delete

        deleted_count = 0
        batch_num = 0

        while deleted_count < records_to_delete_int:
            # Calculate how many more records we can delete
            remaining_to_delete = records_to_delete_int - deleted_count
            current_batch_size = min(batch_size, remaining_to_delete)

            # Use raw SQL for both SELECT and DELETE to avoid Django ORM overhead
            with connection.cursor() as cursor:
                # Get batch of IDs to delete - no offset needed since we're deleting as we go
                cursor.execute(
                    f"""
                    SELECT id FROM {model._meta.db_table}
                    WHERE {team_field} = %s
                    LIMIT %s
                    """,
                    [team_id, current_batch_size],
                )
                batch_ids = [row[0] for row in cursor.fetchall()]

            if not batch_ids:
                logger.info(f"No more records to delete for {model_name}, team_id={team_id}")
                break

            # Delete the batch using raw SQL for better performance
            with connection.cursor() as cursor:
                # Use IN clause with parameterized query
                placeholders = ",".join(["%s"] * len(batch_ids))
                cursor.execute(f"DELETE FROM {model._meta.db_table} WHERE id IN ({placeholders})", batch_ids)
                deleted_in_batch = cursor.rowcount

            deleted_count += deleted_in_batch
            batch_num += 1

            logger.info(
                f"Deleted batch {batch_num} for {model_name}, "
                f"team_id={team_id}, batch_size={deleted_in_batch}, "
                f"total_deleted={deleted_count}/{records_to_delete_int}"
            )

            # If we got fewer records than requested, we're done
            if len(batch_ids) < current_batch_size:
                break

            time.sleep(0.2)  # Sleep to avoid overwhelming the database

        logger.info(f"Completed background deletion for {model_name}, team_id={team_id}, total_deleted={deleted_count}")

    except Exception as e:
        logger.error(f"Error in background deletion for {model_name}, team_id={team_id}: {str(e)}", exc_info=True)
        raise


def _queue_delete_team_recordings(team_ids: list[int], deleted_by: str) -> None:
    import asyncio
    from datetime import timedelta
    from uuid import uuid4

    from temporalio import common

    from posthog.temporal.common.client import async_connect

    from products.session_replay.backend.facade.contracts import DeletionConfig, RecordingsWithTeamInput

    config = DeletionConfig(deleted_by=deleted_by, reason="team deletion")

    async def start_all() -> None:
        temporal = await async_connect()
        await asyncio.gather(
            *[
                temporal.start_workflow(
                    "delete-recordings-with-team",
                    RecordingsWithTeamInput(team_id=team_id, config=config),
                    id=f"delete-recordings-{team_id}-team-{uuid4()}",
                    task_queue=settings.SESSION_REPLAY_TASK_QUEUE,
                    retry_policy=common.RetryPolicy(
                        maximum_attempts=2,
                        initial_interval=timedelta(minutes=1),
                    ),
                )
                for team_id in team_ids
            ]
        )

    asyncio.run(start_all())


@shared_task(
    bind=True,
    base=PushGatewayTask,
    ignore_result=True,
    queue=CeleryQueue.FEATURE_FLAGS_LONG_RUNNING.value,
    # sync_execute wraps TOO_MANY_SIMULTANEOUS_QUERIES/CANNOT_SCHEDULE_TASK into
    # ClickHouseAtCapacity, which CH_TRANSIENT_ERRORS includes.
    # The lock and the checkpoint live in Redis. A retry resumes from the unmoved checkpoint within
    # minutes instead of at the next scheduled run. django-redis re-raises the redis-py error that
    # ConnectionInterrupted wraps. RedisError therefore also covers the cache calls on the lock.
    autoretry_for=(*FEATURE_FLAG_SYNC_TRANSIENT_ERRORS, RedisError),
    retry_backoff=30,
    retry_backoff_max=120,
    max_retries=3,
)
@skip_team_scope_audit
def sync_feature_flag_last_called(self: PushGatewayTask) -> None:
    """
    Sync last_called_at timestamps from ClickHouse $feature_flag_called events to PostgreSQL.

    This task:
    1. Uses Redis locking to prevent concurrent executions
    2. Gets the last sync timestamp from Redis checkpoint
    3. Queries ClickHouse for flag usage since last sync
    4. Bulk updates PostgreSQL with latest timestamps
    5. Updates the sync checkpoint in Redis

    Concurrency Control:
    - Uses Redis cache lock to prevent overlapping runs
    - Lock timeout matches schedule interval (1800s = 30 minutes)
    - Task expires after 1800 seconds if queued but not started (via scheduled.py)
    - No time limits - task runs until complete

    Configuration (via settings.feature_flags):
    - FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE: "events" or "flag_evaluations" (default: "events")
    - FEATURE_FLAG_LAST_CALLED_AT_SYNC_BATCH_SIZE: Bulk update batch size (default: 1000)
    - FEATURE_FLAG_LAST_CALLED_AT_SYNC_CLICKHOUSE_LIMIT: Max ClickHouse results per chunk (default: 100000)
    - FEATURE_FLAG_LAST_CALLED_AT_SYNC_LOOKBACK_DAYS: Fallback lookback period (default: 1)
    - FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_MINUTES: Time window per ClickHouse query chunk (default: 5)
    - FEATURE_FLAG_LAST_CALLED_AT_SYNC_MAX_LOOKBACK_HOURS: Cap on how far back a stale/missing checkpoint can reach (default: 6)
    """
    from datetime import datetime, timedelta

    from django.core.cache import cache

    from posthog.clickhouse.client import sync_execute
    from posthog.models.flag_evaluations.sql import FLAG_EVALUATIONS_TABLE

    from products.feature_flags.backend.models.feature_flag import FeatureFlag

    # Both sources share this checkpoint, so a source switch resumes where the old source stopped.
    # last_called_at only moves forward, so a call that both sources read at the switch changes nothing.
    FEATURE_FLAG_LAST_CALLED_SYNC_KEY = "posthog:feature_flag_last_called_sync:last_timestamp"
    LOCK_KEY = "posthog:feature_flag_last_called_sync:lock"
    LOCK_TIMEOUT = 1800  # 30 minutes = schedule interval (prevents concurrent execution)

    # Attempt to acquire lock
    if not cache.add(LOCK_KEY, "locked", timeout=LOCK_TIMEOUT):
        logger.info("Feature flag sync already running, skipping")
        FEATURE_FLAG_LAST_CALLED_AT_SYNC_LOCK_CONTENTION_COUNTER.inc()
        return

    start_time = timezone.now()

    source = settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_SOURCE
    if source not in ("events", "flag_evaluations"):
        logger.warning("Unknown feature flag sync source, reading events instead", source=source)
        source = "events"

    tag_queries(product=Product.FEATURE_FLAGS, feature=Feature.ENRICHMENT, name="sync_feature_flag_last_called")

    # Create metrics gauges for this task run
    updated_count_gauge = Gauge(
        "posthog_feature_flag_last_called_at_sync_updated_count",
        "Number of feature flags updated in last sync",
        registry=self.metrics_registry,
    )
    events_processed_gauge = Gauge(
        "posthog_feature_flag_last_called_at_sync_events_processed",
        "Number of events processed in last sync",
        registry=self.metrics_registry,
    )
    clickhouse_results_gauge = Gauge(
        "posthog_feature_flag_last_called_at_sync_clickhouse_results",
        "Number of results returned from ClickHouse query",
        registry=self.metrics_registry,
    )
    checkpoint_lag_gauge = Gauge(
        "posthog_feature_flag_last_called_at_sync_checkpoint_lag_seconds",
        "Seconds between checkpoint timestamp and current time",
        registry=self.metrics_registry,
    )
    checkpoint_timestamp_gauge = Gauge(
        "posthog_feature_flag_last_called_at_sync_checkpoint_timestamp_seconds",
        "Unix time of the checkpoint the sync wrote to Redis",
        registry=self.metrics_registry,
    )

    run_failed = False

    try:
        redis_client = get_client()

        def save_checkpoint(checkpoint: datetime) -> None:
            redis_client.set(FEATURE_FLAG_LAST_CALLED_SYNC_KEY, checkpoint.isoformat())
            checkpoint_lag_gauge.set((timezone.now() - checkpoint).total_seconds())
            checkpoint_timestamp_gauge.set(checkpoint.timestamp())

        # Get last sync timestamp from Redis or use lookback. A Redis error on this read propagates so
        # that Celery retries the run. The lookback fallback would rescan up to
        # FEATURE_FLAG_LAST_CALLED_AT_SYNC_MAX_LOOKBACK_HOURS of chunks that the checkpoint already covers.
        last_sync_str = redis_client.get(FEATURE_FLAG_LAST_CALLED_SYNC_KEY)
        last_sync_timestamp = timezone.now() - timedelta(days=settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_LOOKBACK_DAYS)
        if last_sync_str:
            try:
                parsed_timestamp = datetime.fromisoformat(last_sync_str.decode())
                # Ensure timezone-aware to avoid comparison issues with timezone.now()
                last_sync_timestamp = (
                    parsed_timestamp if parsed_timestamp.tzinfo else timezone.make_aware(parsed_timestamp)
                )
            except ValueError as e:
                logger.warning("Failed to parse last sync timestamp", error=str(e))

        # Cap lookback to prevent excessive scanning when checkpoint is stale/missing.
        # Capture now once to avoid drift between max_lookback and current_sync_timestamp.
        now = timezone.now()
        max_lookback = now - timedelta(hours=settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_MAX_LOOKBACK_HOURS)
        if last_sync_timestamp < max_lookback:
            logger.warning(
                "Feature flag sync checkpoint too old, capping lookback",
                original_checkpoint=last_sync_timestamp.isoformat(),
                capped_to=max_lookback.isoformat(),
            )
            last_sync_timestamp = max_lookback

        # Stop short of now so rows that have not reached ClickHouse or the replica answering this
        # query yet fall into the next run's window rather than being skipped for good.
        buffer_seconds = (
            settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_FLAG_EVALUATIONS_BUFFER_SECONDS
            if source == "flag_evaluations"
            else settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_REPLICATION_BUFFER_SECONDS
        )
        current_sync_timestamp = now - timedelta(seconds=buffer_seconds)
        window_seconds = (current_sync_timestamp - last_sync_timestamp).total_seconds()

        logger.info(
            "Starting feature flag sync",
            source=source,
            last_sync_timestamp=last_sync_timestamp.isoformat(),
            current_sync_timestamp=current_sync_timestamp.isoformat(),
            window_seconds=window_seconds,
        )

        # Build time chunks to keep each ClickHouse query under the max_bytes_to_read limit
        chunk_size = timedelta(minutes=settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_MINUTES)
        chunk_start = last_sync_timestamp
        chunks: list[tuple[datetime, datetime]] = []
        while chunk_start < current_sync_timestamp:
            chunk_end = min(chunk_start + chunk_size, current_sync_timestamp)
            chunks.append((chunk_start, chunk_end))
            chunk_start = chunk_end

        # Query ClickHouse in chunks to avoid exceeding max_bytes_to_read.
        # Merge results across chunks: keep max timestamp per (team_id, flag_key) and sum counts.
        merged_results: dict[tuple[int, str], tuple[datetime | None, int]] = {}
        total_clickhouse_results = 0

        # ORDER BY ensures the most recent rows survive if LIMIT truncates results.
        # Celery forces Workload.OFFLINE, so this query lands on
        # CLICKHOUSE_OFFLINE_CLUSTER_HOST. There, `events_recent` and
        # `distributed_events_recent` are both Distributed proxies over the same
        # `sharded_events_recent` data, but they resolve through different clusters:
        # `distributed_events_recent` reads the batch-export shard through both of its
        # replicas, while `events_recent` is pinned to a single replica, so one
        # unavailable node fails the entire scan with nothing to fall back to.
        # `posthog/models/event/sql.py` defines the two identically, so dev and CI cannot
        # tell them apart and no test covers the difference. Check the live offline host
        # rather than this repo before changing the table.
        events_query = """
            SELECT
                team_id,
                JSONExtractString(properties, '$feature_flag') as flag_key,
                max(timestamp) as last_called_at,
                count() as call_count
            FROM distributed_events_recent
            PREWHERE event = '$feature_flag_called'
              AND inserted_at > %(last_sync_timestamp)s
              AND inserted_at <= %(current_sync_timestamp)s
            WHERE JSONExtractString(properties, '$feature_flag') != ''
              AND timestamp <= %(current_sync_timestamp)s
            GROUP BY team_id, flag_key
            ORDER BY last_called_at DESC
            LIMIT %(limit)s
        """
        flag_evaluations_query = f"""
            SELECT
                team_id,
                flag_key,
                max(timestamp) as last_called_at,
                count() as call_count
            FROM {FLAG_EVALUATIONS_TABLE}
            PREWHERE inserted_at > %(last_sync_timestamp)s
              AND inserted_at <= %(current_sync_timestamp)s
            WHERE flag_key != ''
              AND timestamp <= %(current_sync_timestamp)s
            GROUP BY team_id, flag_key
            ORDER BY last_called_at DESC
            LIMIT %(limit)s
        """
        chunk_query = flag_evaluations_query if source == "flag_evaluations" else events_query

        limit_hit = False
        chunk_failures = 0
        first_chunk_error: Exception | None = None

        # The checkpoint may only advance over an unbroken run of successful chunks from
        # the start of the window. A chunk that fails leaves its window unread, so
        # everything from that point on has to be retried by the next run rather than
        # skipped, which would silently lose flag calls.
        checkpoint_timestamp = last_sync_timestamp

        for chunk_start_ts, chunk_end_ts in chunks:
            try:
                chunk_result = sync_execute(
                    chunk_query,
                    {
                        "last_sync_timestamp": chunk_start_ts,
                        "current_sync_timestamp": chunk_end_ts,
                        "limit": settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_CLICKHOUSE_LIMIT,
                    },
                    settings={
                        "max_execution_time": settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_QUERY_TIMEOUT_SECONDS,
                        # When every replica of a shard lags past max_replica_delay_for_distributed_queries,
                        # the default fallback reads a stale replica and returns a result with rows missing.
                        # The checkpoint would then move past those rows. With the fallback off, ClickHouse
                        # fails the chunk, so the checkpoint stops before it.
                        "fallback_to_stale_replicas_for_distributed_queries": 0,
                    },
                )
            except Exception as e:
                # Transient errors are what autoretry_for is for. ClickHouseAtCapacity in
                # particular means the cluster is already shedding load, so the useful
                # response is to abandon the run and let Celery retry it with backoff rather
                # than keep querying. Swallowing one here would report a successful sync and
                # skip the retry that recovers these runs today.
                if isinstance(e, FEATURE_FLAG_SYNC_TRANSIENT_ERRORS):
                    raise

                chunk_failures += 1
                if first_chunk_error is None:
                    first_chunk_error = e
                logger.warning(
                    "Feature flag sync chunk failed",
                    chunk_start=chunk_start_ts.isoformat(),
                    chunk_end=chunk_end_ts.isoformat(),
                    error=str(e),
                )
                # Nothing has been read yet, so the checkpoint cannot advance and the run
                # re-raises below. Sweeping the rest of the window would query every
                # remaining chunk against a cluster that just failed one and then discard
                # every result. A failure after a successful chunk is different: the later
                # chunks are still worth reading, they just cannot move the checkpoint
                # past the gap.
                if checkpoint_timestamp == last_sync_timestamp:
                    break
                continue

            if not chunk_failures:
                checkpoint_timestamp = chunk_end_ts

            if chunk_result:
                total_clickhouse_results += len(chunk_result)
                if len(chunk_result) >= settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_CLICKHOUSE_LIMIT:
                    limit_hit = True

                for row in chunk_result:
                    team_id, flag_key, ts, count = row
                    key = (team_id, flag_key)
                    existing = merged_results.get(key)
                    if existing is None:
                        merged_results[key] = (ts, count)
                    else:
                        existing_ts, existing_count = existing
                        if ts is not None and existing_ts is not None:
                            best_ts = max(ts, existing_ts)
                        else:
                            best_ts = ts if ts is not None else existing_ts
                        merged_results[key] = (best_ts, existing_count + count)

        if limit_hit:
            FEATURE_FLAG_LAST_CALLED_AT_SYNC_LIMIT_HIT_COUNTER.inc()

        if chunk_failures:
            FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_FAILURE_COUNTER.inc(chunk_failures)
            logger.warning(
                "Feature flag sync had failed chunks",
                chunk_failures=chunk_failures,
                chunks_total=len(chunks),
                checkpoint_timestamp=checkpoint_timestamp.isoformat(),
            )
            # The checkpoint did not move, so this run made no forward progress at all and
            # the next one will rescan the same window. Re-raise the first error rather
            # than reporting a successful sync, both so the failure is visible and so the
            # transient ClickHouse errors in autoretry_for still trigger a Celery retry.
            # Results from any later chunk that did succeed are dropped, which is safe:
            # they are re-read on the next run, and last_called_at is only ever advanced.
            if first_chunk_error is not None and checkpoint_timestamp == last_sync_timestamp:
                raise first_chunk_error

        if not merged_results:
            # Advance the checkpoint even when no results, so the next run starts from the
            # end of the window that was read instead of rescanning it
            save_checkpoint(checkpoint_timestamp)

            # Emit metrics for no-results case
            updated_count_gauge.set(0)
            events_processed_gauge.set(0)
            clickhouse_results_gauge.set(0)

            logger.info(
                "Feature flag sync completed with no events",
                duration_seconds=(timezone.now() - start_time).total_seconds(),
                chunks_processed=len(chunks),
            )
            return

        # Build lookup map from merged results. Skip flag keys containing NUL bytes:
        # Postgres can't store them, so they can never match a real FeatureFlag.key,
        # and passing one into the key__in query below raises psycopg.DataError.
        flag_updates: dict[tuple[int, str], datetime] = {}
        for (team_id, flag_key), (ts, _count) in merged_results.items():
            if ts is not None and "\x00" not in flag_key:
                flag_updates[(team_id, flag_key)] = ts

        if not flag_updates:
            save_checkpoint(checkpoint_timestamp)
            logger.info(
                "Feature flag sync: no valid timestamps to update",
                chunks_processed=len(chunks),
            )
            clickhouse_results_gauge.set(total_clickhouse_results)
            updated_count_gauge.set(0)
            events_processed_gauge.set(0)
            return

        # Fetch flags matching any (team_id, key) combination from updates.
        # This may over-fetch cross-product matches (e.g. team A's flag
        # that shares a key with team B), but the in-memory flag_updates.get()
        # check below filters those out.
        team_ids = {team_id for team_id, _ in flag_updates}
        flag_keys = {flag_key for _, flag_key in flag_updates}
        flags = FeatureFlag.objects.filter(team_id__in=team_ids, key__in=flag_keys)

        flags_to_update = []
        for flag in flags:
            new_timestamp = flag_updates.get((flag.team_id, flag.key))
            if new_timestamp:
                # Ensure timestamp from ClickHouse is timezone-aware before comparison
                new_timestamp = new_timestamp if new_timestamp.tzinfo else timezone.make_aware(new_timestamp)
                if flag.last_called_at is None or flag.last_called_at < new_timestamp:
                    flag.last_called_at = new_timestamp
                    flags_to_update.append(flag)

        # Perform bulk update
        updated_count = 0
        if flags_to_update:
            try:
                FeatureFlag.objects.bulk_update(
                    flags_to_update,
                    ["last_called_at"],
                    batch_size=settings.FEATURE_FLAG_LAST_CALLED_AT_SYNC_BATCH_SIZE,
                )
                updated_count = len(flags_to_update)
            except Exception as e:
                capture_exception(
                    e,
                    additional_properties={
                        "feature": "feature_flags",
                        "task": "sync_feature_flag_last_called",
                        "flags_count": len(flags_to_update),
                    },
                )
                raise

        # Set final checkpoint to the end of the last window that was read successfully
        save_checkpoint(checkpoint_timestamp)

        duration = (timezone.now() - start_time).total_seconds()
        processed_events = sum(count for _ts, count in merged_results.values())

        # Emit metrics for successful completion
        updated_count_gauge.set(updated_count)
        events_processed_gauge.set(processed_events)
        clickhouse_results_gauge.set(total_clickhouse_results)

        logger.info(
            "Feature flag sync completed",
            updated_count=updated_count,
            processed_events=processed_events,
            clickhouse_results=total_clickhouse_results,
            duration_seconds=duration,
            chunks_processed=len(chunks),
        )

        # Alert if approaching schedule interval (25 min warning threshold)
        if duration > 1500:
            logger.warning(
                "Feature flag sync taking longer than expected",
                duration_seconds=duration,
                updated_count=updated_count,
                processed_events=processed_events,
                chunks_processed=len(chunks),
                recommendation="Consider reducing FEATURE_FLAG_LAST_CALLED_AT_SYNC_CHUNK_MINUTES",
            )

    except Exception as e:
        run_failed = True
        duration = (timezone.now() - start_time).total_seconds()
        logger.exception("Feature flag sync failed", error=e, duration_seconds=duration)
        properties = {"feature": "feature_flags", "task": "sync_feature_flag_last_called"}
        if isinstance(e, UnknownPacketFromServerError):
            # The driver puts the unexpected packet number and the host in the message, so every
            # occurrence fingerprints as a new error tracking issue. Group them under one issue.
            properties["$exception_fingerprint"] = "sync_feature_flag_last_called.UnknownPacketFromServerError"
        capture_exception(e, additional_properties=properties)
        raise
    finally:
        if not run_failed and (self.request.retries or 0) > 0:
            FEATURE_FLAG_LAST_CALLED_AT_SYNC_RETRY_RECOVERY_COUNTER.inc()

        # Always release the lock. A failed delete must not replace the exception that the try block
        # raised. The lock expires on its own after LOCK_TIMEOUT.
        safe_cache_delete(LOCK_KEY)


@shared_task(ignore_result=True, time_limit=7200)
@skip_team_scope_audit
def refresh_activity_log_fields_cache(flush: bool = False, hours_back: int = 14) -> None:
    """
    Refresh fields cache for large organizations.

    Args:
        flush: If True, delete existing cache and rebuild from scratch
        hours_back: Number of hours to look back (default: 14 = 12h schedule + 2h buffer)
    """

    from uuid import UUID

    from django.db.models import Count

    from posthog.api.advanced_activity_logs.constants import BATCH_SIZE, SAMPLING_PERCENTAGE, SMALL_ORG_THRESHOLD
    from posthog.api.advanced_activity_logs.field_discovery import AdvancedActivityLogFieldDiscovery
    from posthog.api.advanced_activity_logs.fields_cache import delete_cached_fields
    from posthog.models import Organization
    from posthog.models.activity_logging.activity_log import ActivityLog

    def _process_org_with_flush(discovery: AdvancedActivityLogFieldDiscovery, org_id: UUID) -> None:
        """Rebuild cache from scratch with sampling."""
        deleted = delete_cached_fields(str(org_id))
        logger.info(f"Flushed cache for org {org_id}: {deleted}")

        record_count = discovery._get_org_record_count()
        estimated_sampled_records = int(record_count * (SAMPLING_PERCENTAGE / 100))
        total_batches = (estimated_sampled_records + BATCH_SIZE - 1) // BATCH_SIZE

        logger.info(
            f"Rebuilding cache for org {org_id} from scratch: "
            f"{record_count} total records, sampling {estimated_sampled_records} records"
        )

        for batch_num in range(total_batches):
            offset = batch_num * BATCH_SIZE
            records = discovery.get_sampled_records(limit=BATCH_SIZE, offset=offset)
            discovery.process_batch_for_large_org(records)

    def _process_org_incremental(discovery: AdvancedActivityLogFieldDiscovery, org_id: UUID, hours_back: int) -> int:
        """Process recent records with 100% coverage."""
        recent_queryset = discovery.get_activity_logs_queryset(hours_back=hours_back)
        recent_count = recent_queryset.count()

        logger.info(f"Processing {recent_count} records from last {hours_back}h for org {org_id} (100% coverage)")

        for batch_num in range(0, recent_count, BATCH_SIZE):
            records = [
                {"scope": record["scope"], "detail": record["detail"]}
                for record in recent_queryset.values("scope", "detail")[batch_num : batch_num + BATCH_SIZE]
            ]
            if records:
                discovery.process_batch_for_large_org(records, hours_back=hours_back)

        return recent_count

    mode = "FLUSH" if flush else f"INCREMENTAL (last {hours_back}h, 100% coverage)"
    logger.info(f"[refresh_activity_log_fields_cache] running task in {mode} mode")

    large_org_data = (
        ActivityLog.objects.values("organization_id")
        .annotate(activity_count=Count("id"))
        .filter(activity_count__gt=SMALL_ORG_THRESHOLD)
        .order_by("-activity_count")
    )

    large_org_ids = [data["organization_id"] for data in large_org_data if data["organization_id"]]
    large_orgs = list(Organization.objects.filter(id__in=large_org_ids))

    org_count = len(large_orgs)
    logger.info(f"[refresh_activity_log_fields_cache] processing {org_count} large organizations")

    processed_orgs = 0
    total_recent_records = 0

    for org in large_orgs:
        try:
            discovery = AdvancedActivityLogFieldDiscovery(org.id)

            if flush:
                _process_org_with_flush(discovery, org.id)
            else:
                recent_count = _process_org_incremental(discovery, org.id, hours_back)
                total_recent_records += recent_count

            processed_orgs += 1

        except Exception as e:
            logger.exception(
                "Failed to refresh activity log fields cache for org",
                org_id=org.id,
                mode=mode,
                error=e,
            )
            capture_exception(e)

    if not flush:
        logger.info(
            f"[refresh_activity_log_fields_cache] completed for {processed_orgs}/{org_count} organizations "
            f"in {mode} mode. Total recent records processed: {total_recent_records}"
        )
    else:
        logger.info(
            f"[refresh_activity_log_fields_cache] completed flush and rebuild for "
            f"{processed_orgs}/{org_count} organizations"
        )


# Registered under the previous name, so messages queued by the previous deploy still run.
@shared_task(ignore_result=True, name="posthog.tasks.tasks.sync_user_product_lists_for_new_team")
@skip_team_scope_audit
def star_default_products_for_new_team(team_id: int) -> None:
    """
    Star the default products for all users who have access to a new team.
    Called during project creation to avoid request timeouts for large organizations.
    """
    from posthog.models.file_system.starred_products import star_default_products
    from posthog.models.team import Team

    try:
        team = Team.objects.get(id=team_id)
    except Team.DoesNotExist:
        logger.info("star_default_products_for_new_team: Team not found, skipping", team_id=team_id)
        return

    # Environments of a project share its sidebar stars. Seeding a new environment would restore
    # defaults that users of the project already removed.
    if Team.objects.filter(project_id=team.project_id).exclude(id=team.id).exists():
        logger.info("star_default_products_for_new_team: Team is a new environment, skipping", team_id=team_id)
        return

    users = list(team.all_users_with_access())
    logger.info(
        "star_default_products_for_new_team: Starting",
        team_id=team_id,
        user_count=len(users),
    )

    for user in users:
        star_default_products(user, team)

    logger.info("star_default_products_for_new_team: Completed", team_id=team_id)


# PushGatewayTask pushes the time of the last successful run, which an alert can watch to see that the refresh stopped.
# The limits end a run before the next one starts, every REFRESH_INTERVAL_SECONDS (300 seconds), so runs never overlap.
@shared_task(bind=True, base=PushGatewayTask, ignore_result=True, soft_time_limit=240, time_limit=270)
def refresh_workload_custom_issuers(self: PushGatewayTask) -> None:
    from posthog.workload_identity.custom_issuer import REFRESH_INTERVAL_SECONDS, trusted_custom_issuers

    issuers = trusted_custom_issuers()
    Gauge(
        "posthog_workload_custom_issuers_trusted",
        "Custom OIDC issuers that a live, enabled trust policy trusts, which each refresh reads.",
        registry=self.metrics_registry,
    ).set(len(issuers))
    # One task per issuer, so a slow issuer delays only its own read, not every other organization's.
    for issuer in issuers:
        refresh_workload_custom_issuer.apply_async((issuer,), expires=REFRESH_INTERVAL_SECONDS)


# Past the read's two fetches, each with a 10 second deadline, so a slow issuer can't hold a worker for long.
@shared_task(ignore_result=True, soft_time_limit=30, time_limit=40)
def refresh_workload_custom_issuer(issuer: str) -> None:
    from posthog.workload_identity.custom_issuer import refresh_custom_issuer

    refresh_custom_issuer(issuer)
