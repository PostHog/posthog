import random
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Protocol, cast
from uuid import UUID

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Count, F, Min, Q
from django.utils import timezone as django_timezone

from posthog.dataclasses import frozen
from posthog.temporal.oauth import MCP_SCOPE_PRESETS, SCOUT_SCOPE_PRESETS, PosthogMcpScopes

from products.tasks.backend.metrics import (
    SCHEDULED_TASK_RUN_DUE,
    SCHEDULED_TASK_RUN_MATERIALIZATION_TOTAL,
    SCHEDULED_TASK_RUN_OLDEST_DUE_AGE_SECONDS,
    WORKFLOW_DISPATCH_CLAIMED,
    WORKFLOW_DISPATCH_CREATED_TOTAL,
    WORKFLOW_DISPATCH_DEAD_TOTAL,
    WORKFLOW_DISPATCH_LEASE_EXPIRED_TOTAL,
    WORKFLOW_DISPATCH_OLDEST_READY_AGE_SECONDS,
    WORKFLOW_DISPATCH_READY,
    observe_task_run_dispatch_callback,
)
from products.tasks.backend.models import Task, TaskRun, TaskWorkflowDispatch, execute_after_commit
from products.tasks.backend.task_done import wake_refusal
from products.tasks.backend.task_run_sync import sync_task_statuses_on_commit
from products.tasks.backend.temporal.process_task.workflow import PendingFollowup

DISPATCH_PAYLOAD_VERSION = 1
SCHEDULED_ARTIFACT_PREPARATION_GRACE = timedelta(minutes=5)


@frozen
class WorkflowDispatchOptions:
    user_id: int | None = None
    create_pr: bool = True
    posthog_mcp_scopes: PosthogMcpScopes = "read_only"
    slack_thread_context: dict[str, Any] | None = None
    prewarmed: bool = False
    workflow_id_prefix: str | None = None
    initial_message: PendingFollowup | None = None
    skip_user_check: bool = False


@frozen
class RestartSnapshot:
    status: str
    environment: str
    completed_at: str | None
    queued_at: str | None
    state: dict[str, Any]


class SlackThreadContextLike(Protocol):
    def to_dict(self) -> dict[str, Any]: ...


def build_create_payload(options: WorkflowDispatchOptions) -> dict[str, Any]:
    return {
        "version": DISPATCH_PAYLOAD_VERSION,
        "user_id": options.user_id,
        "create_pr": options.create_pr,
        "posthog_mcp_scopes": options.posthog_mcp_scopes,
        "slack_thread_context": options.slack_thread_context,
        "prewarmed": options.prewarmed,
        "skip_user_check": options.skip_user_check,
        "initial_message": asdict(options.initial_message) if options.initial_message else None,
    }


def parse_create_payload(payload: dict[str, Any]) -> WorkflowDispatchOptions:
    if payload.get("version") != DISPATCH_PAYLOAD_VERSION:
        raise ValueError("Unsupported workflow dispatch payload version")
    initial_message = payload.get("initial_message")
    return WorkflowDispatchOptions(
        user_id=payload.get("user_id"),
        create_pr=payload["create_pr"],
        posthog_mcp_scopes=payload["posthog_mcp_scopes"],
        slack_thread_context=payload.get("slack_thread_context"),
        prewarmed=payload.get("prewarmed", False),
        skip_user_check=payload.get("skip_user_check", False),
        initial_message=PendingFollowup(**initial_message) if initial_message else None,
    )


def build_restart_payload(user_id: int | None, snapshot: RestartSnapshot) -> dict[str, Any]:
    return {"version": DISPATCH_PAYLOAD_VERSION, "user_id": user_id, "snapshot": asdict(snapshot)}


def parse_restart_payload(payload: dict[str, Any]) -> tuple[int | None, RestartSnapshot]:
    if payload.get("version") != DISPATCH_PAYLOAD_VERSION:
        raise ValueError("Unsupported workflow dispatch payload version")
    return payload.get("user_id"), RestartSnapshot(**payload["snapshot"])


def create_dispatch(task_run: TaskRun, kind: str, payload: dict[str, Any], workflow_id: str) -> TaskWorkflowDispatch:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Workflow dispatch creation requires an atomic transaction")
    defaults = {
        "team_id": task_run.team_id,
        "workflow_id": workflow_id,
        "payload": payload,
        "status": TaskWorkflowDispatch.Status.PENDING,
        "attempt_count": 0,
        "next_attempt_at": django_timezone.now(),
        "claimed_by": "",
        "lease_expires_at": None,
        "accepted_at": None,
        "last_error": "",
        "enqueued_at": django_timezone.now(),
    }
    queryset = TaskWorkflowDispatch.objects.for_team(task_run.team_id)
    if kind == TaskWorkflowDispatch.Kind.RESTART:
        dispatch, created = queryset.update_or_create(task_run=task_run, dispatch_kind=kind, defaults=defaults)
    else:
        dispatch, created = queryset.get_or_create(task_run=task_run, dispatch_kind=kind, defaults=defaults)
    if created:
        WORKFLOW_DISPATCH_CREATED_TOTAL.labels(kind=kind).inc()
    return dispatch


def _validated_scheduled_mcp_scopes(value: object) -> PosthogMcpScopes | None:
    if isinstance(value, str):
        return cast(PosthogMcpScopes, value) if value in MCP_SCOPE_PRESETS else None
    if isinstance(value, list) and all(isinstance(scope, str) for scope in value):
        return cast(PosthogMcpScopes, value)
    if isinstance(value, dict):
        preset = value.get("preset")
        extra_write_scopes = value.get("extra_write_scopes")
        if (
            preset in SCOUT_SCOPE_PRESETS
            and isinstance(extra_write_scopes, list)
            and all(isinstance(scope, str) for scope in extra_write_scopes)
        ):
            return cast(PosthogMcpScopes, value)
    return None


def _scheduled_dispatch_options(task_run: TaskRun) -> WorkflowDispatchOptions | None:
    state = task_run.state if isinstance(task_run.state, dict) else {}
    pending = state.get("pending_dispatch")
    if not isinstance(pending, dict):
        return None

    user_id = pending.get("user_id")
    create_pr = pending.get("create_pr")
    posthog_mcp_scopes = _validated_scheduled_mcp_scopes(pending.get("posthog_mcp_scopes"))
    workflow_id_prefix = pending.get("workflow_id_prefix")
    slack_thread_context = pending.get("slack_thread_context")
    if (
        not isinstance(user_id, int)
        or isinstance(user_id, bool)
        or not isinstance(create_pr, bool)
        or posthog_mcp_scopes is None
        or (workflow_id_prefix is not None and not isinstance(workflow_id_prefix, str))
        or (slack_thread_context is not None and not isinstance(slack_thread_context, dict))
    ):
        return None
    return WorkflowDispatchOptions(
        user_id=user_id,
        create_pr=create_pr,
        posthog_mcp_scopes=posthog_mcp_scopes,
        slack_thread_context=slack_thread_context,
        workflow_id_prefix=workflow_id_prefix,
    )


def _prepare_scheduled_dispatch(
    task_run: TaskRun,
    existing_dispatch: tuple[str, str] | None,
    now: datetime,
) -> TaskWorkflowDispatch | None:
    if "pending_artifact_retention" in task_run.state:
        raise ValueError("Scheduled attachment preparation did not finish")
    options = _scheduled_dispatch_options(task_run)
    if options is None:
        raise ValueError("Invalid scheduled dispatch options")

    default_workflow_id = TaskRun.get_workflow_id(task_run.task_id, task_run.id)
    workflow_id = TaskRun.get_workflow_id(task_run.task_id, task_run.id, options.workflow_id_prefix)
    max_length = TaskWorkflowDispatch._meta.get_field("workflow_id").max_length
    if max_length is not None and len(workflow_id) > max_length:
        raise ValueError("Scheduled workflow ID exceeds the dispatch field length")
    if existing_dispatch is not None:
        if existing_dispatch[1] == TaskWorkflowDispatch.Status.DEAD:
            raise ValueError("Scheduled dispatch is already dead")
        workflow_id = existing_dispatch[0]

    if workflow_id != default_workflow_id:
        task_run.state = {**task_run.state, "workflow_id": workflow_id}
        task_run.updated_at = now
    if existing_dispatch is not None:
        return None
    return TaskWorkflowDispatch(
        team_id=task_run.team.parent_team_id or task_run.team_id,
        task_run_id=task_run.id,
        workflow_id=workflow_id,
        dispatch_kind=TaskWorkflowDispatch.Kind.CREATE,
        payload=build_create_payload(options),
        status=TaskWorkflowDispatch.Status.PENDING,
        enqueued_at=now,
        next_attempt_at=now,
        created_at=now,
        updated_at=now,
    )


def materialize_due_scheduled_task_runs(batch_size: int) -> int:
    if batch_size <= 0:
        return 0

    now = django_timezone.now()
    with transaction.atomic():
        # Rows stop matching this partial-index scan as soon as they become QUEUED. Repeated
        # LIMIT queries therefore page through the due set without OFFSET, and SKIP LOCKED lets
        # dispatcher replicas drain it concurrently without coordinating outside Postgres.
        task_runs = list(
            TaskRun.objects.filter(
                status=TaskRun.Status.NOT_STARTED,
                environment=TaskRun.Environment.CLOUD,
                scheduled_at__lte=now,
            )
            .filter(
                ~Q(state__has_key="pending_artifact_retention")
                | Q(created_at__lte=now - SCHEDULED_ARTIFACT_PREPARATION_GRACE)
            )
            .select_related("team", "task")
            .only(
                "id",
                "task_id",
                "team_id",
                "team__parent_team_id",
                "state",
                "scheduled_at",
                "task__id",
                "task__team_id",
                "task__profile",
                "task__status",
            )
            .order_by("scheduled_at", "id")
            .select_for_update(of=("self",), skip_locked=True)[:batch_size]
        )
        if not task_runs:
            return 0

        deleted_task_ids = set(
            Task.objects.filter(id__in={task_run.task_id for task_run in task_runs}, deleted=True).values_list(
                "id", flat=True
            )
        )
        existing_dispatches = {
            task_run_id: (workflow_id, status)
            for task_run_id, workflow_id, status in TaskWorkflowDispatch.objects.unscoped()
            .filter(
                task_run_id__in=[task_run.id for task_run in task_runs],
                dispatch_kind=TaskWorkflowDispatch.Kind.CREATE,
            )
            .values_list("task_run_id", "workflow_id", "status")
        }
        dispatches: list[TaskWorkflowDispatch] = []
        valid_run_ids: list[UUID] = []
        invalid_run_ids: list[UUID] = []
        cancelled_run_ids: list[UUID] = []
        done_run_ids: list[UUID] = []
        prefixed_runs: list[TaskRun] = []
        for task_run in task_runs:
            if task_run.task_id in deleted_task_ids:
                cancelled_run_ids.append(task_run.id)
                continue
            if wake_refusal(task_run.task, source="scheduled") is not None:
                done_run_ids.append(task_run.id)
                continue
            try:
                dispatch = _prepare_scheduled_dispatch(task_run, existing_dispatches.get(task_run.id), now)
            except ValueError:
                invalid_run_ids.append(task_run.id)
                continue
            if dispatch is not None:
                dispatches.append(dispatch)
            if task_run.workflow_id != TaskRun.get_workflow_id(task_run.task_id, task_run.id):
                prefixed_runs.append(task_run)
            valid_run_ids.append(task_run.id)

        TaskRun.objects.bulk_update(prefixed_runs, ["state", "updated_at"], batch_size=batch_size)
        TaskWorkflowDispatch.objects.unscoped().bulk_create(dispatches, batch_size=batch_size, ignore_conflicts=True)
        TaskRun.objects.filter(id__in=valid_run_ids, status=TaskRun.Status.NOT_STARTED).update(
            status=TaskRun.Status.QUEUED,
            queued_at=now,
            updated_at=now,
        )
        TaskRun.objects.filter(id__in=invalid_run_ids, status=TaskRun.Status.NOT_STARTED).update(
            status=TaskRun.Status.FAILED,
            completed_at=now,
            error_message=(
                "Couldn't start this scheduled task because its configuration is incomplete. "
                "Create a new scheduled task, and contact support if this keeps happening."
            ),
            updated_at=now,
        )
        TaskRun.objects.filter(id__in=cancelled_run_ids, status=TaskRun.Status.NOT_STARTED).update(
            status=TaskRun.Status.CANCELLED,
            completed_at=now,
            error_message="This scheduled run was canceled because the task was deleted.",
            updated_at=now,
        )
        TaskRun.objects.filter(id__in=done_run_ids, status=TaskRun.Status.NOT_STARTED).update(
            status=TaskRun.Status.CANCELLED,
            completed_at=now,
            error_message="This scheduled run was canceled because the task is done.",
            updated_at=now,
        )
        sync_task_statuses_on_commit(task_run.task_id for task_run in task_runs)

    SCHEDULED_TASK_RUN_MATERIALIZATION_TOTAL.labels(outcome="materialized").inc(len(valid_run_ids))
    WORKFLOW_DISPATCH_CREATED_TOTAL.labels(kind=TaskWorkflowDispatch.Kind.CREATE).inc(len(dispatches))
    SCHEDULED_TASK_RUN_MATERIALIZATION_TOTAL.labels(outcome="invalid").inc(len(invalid_run_ids))
    SCHEDULED_TASK_RUN_MATERIALIZATION_TOTAL.labels(outcome="cancelled").inc(len(cancelled_run_ids))
    SCHEDULED_TASK_RUN_MATERIALIZATION_TOTAL.labels(outcome="task_done").inc(len(done_run_ids))
    _observe_runs_started_beside_live_runs(valid_run_ids)
    return len(valid_run_ids)


def _observe_runs_started_beside_live_runs(run_ids: list[UUID]) -> None:
    if not run_ids:
        return
    with transaction.atomic():
        tasks = {
            task.id: task
            for task in Task.objects.select_for_update()
            .filter(id__in=TaskRun.objects.filter(id__in=run_ids).values("task_id"))
            .order_by("id")
        }
        for task_run in TaskRun.objects.filter(id__in=run_ids).select_related("task"):
            tasks[task_run.task_id].observe_run_started_beside_live_runs(task_run)


def claim_dispatches(instance_id: str, batch_size: int, lease: timedelta) -> list[TaskWorkflowDispatch]:
    if batch_size <= 0:
        return []

    now = django_timezone.now()
    with transaction.atomic():
        # Reclaim expired leases first so a sustained pending backlog cannot starve work
        # whose previous dispatcher died. Separate scans let each status use its ordered
        # partial index instead of scanning and sorting the whole ready outbox for an OR.
        expired_rows = list(
            TaskWorkflowDispatch.objects.unscoped()
            .filter(status=TaskWorkflowDispatch.Status.CLAIMED, lease_expires_at__lte=now)
            .order_by("lease_expires_at", "next_attempt_at", "created_at")
            .select_for_update(skip_locked=True)[:batch_size]
        )
        remaining = batch_size - len(expired_rows)
        pending_rows = (
            list(
                TaskWorkflowDispatch.objects.unscoped()
                .filter(status=TaskWorkflowDispatch.Status.PENDING, next_attempt_at__lte=now)
                .order_by("next_attempt_at", "created_at")
                .select_for_update(skip_locked=True)[:remaining]
            )
            if remaining
            else []
        )
        rows = expired_rows + pending_rows
        if expired_rows:
            WORKFLOW_DISPATCH_LEASE_EXPIRED_TOTAL.inc(len(expired_rows))
        ids = [row.id for row in rows]
        TaskWorkflowDispatch.objects.unscoped().filter(id__in=ids).update(
            status=TaskWorkflowDispatch.Status.CLAIMED,
            claimed_by=instance_id,
            lease_expires_at=now + lease,
            attempt_count=F("attempt_count") + 1,
        )
        for row in rows:
            row.status = TaskWorkflowDispatch.Status.CLAIMED
            row.claimed_by = instance_id
            row.lease_expires_at = now + lease
            row.attempt_count += 1
        return rows


def sample_dispatch_metrics() -> None:
    now = django_timezone.now()
    values = (
        TaskWorkflowDispatch.objects.unscoped()
        .filter(status__in=[TaskWorkflowDispatch.Status.PENDING, TaskWorkflowDispatch.Status.CLAIMED])
        .aggregate(
            ready=Count("id", filter=Q(status=TaskWorkflowDispatch.Status.PENDING, next_attempt_at__lte=now)),
            claimed=Count("id", filter=Q(status=TaskWorkflowDispatch.Status.CLAIMED)),
            oldest_ready=Min(
                "enqueued_at", filter=Q(status=TaskWorkflowDispatch.Status.PENDING, next_attempt_at__lte=now)
            ),
        )
    )
    WORKFLOW_DISPATCH_READY.set(values["ready"] or 0)
    WORKFLOW_DISPATCH_CLAIMED.set(values["claimed"] or 0)
    oldest = values["oldest_ready"]
    WORKFLOW_DISPATCH_OLDEST_READY_AGE_SECONDS.set(max(0.0, (now - oldest).total_seconds()) if oldest else 0)

    scheduled_values = TaskRun.objects.filter(
        status=TaskRun.Status.NOT_STARTED,
        environment=TaskRun.Environment.CLOUD,
        scheduled_at__lte=now,
        task__deleted=False,
    ).aggregate(ready=Count("id"), oldest_ready=Min("scheduled_at"))
    SCHEDULED_TASK_RUN_DUE.set(scheduled_values["ready"] or 0)
    oldest_scheduled = scheduled_values["oldest_ready"]
    SCHEDULED_TASK_RUN_OLDEST_DUE_AGE_SECONDS.set(
        max(0.0, (now - oldest_scheduled).total_seconds()) if oldest_scheduled else 0
    )


def dispatch_exceeded_max_age(
    dispatch: TaskWorkflowDispatch, max_age_seconds: int, *, now: datetime | None = None
) -> bool:
    current_time = now or django_timezone.now()
    return current_time - dispatch.enqueued_at > timedelta(seconds=max_age_seconds)


def renew_leases(instance_id: str, dispatch_ids: list[Any], lease: timedelta) -> int:
    return (
        TaskWorkflowDispatch.objects.unscoped()
        .filter(id__in=dispatch_ids, claimed_by=instance_id, status=TaskWorkflowDispatch.Status.CLAIMED)
        .update(lease_expires_at=django_timezone.now() + lease)
    )


def mark_accepted(dispatch_id: Any, instance_id: str) -> int:
    return (
        TaskWorkflowDispatch.objects.unscoped()
        .filter(id=dispatch_id, claimed_by=instance_id, status=TaskWorkflowDispatch.Status.CLAIMED)
        .update(
            status=TaskWorkflowDispatch.Status.ACCEPTED,
            accepted_at=django_timezone.now(),
            claimed_by="",
            lease_expires_at=None,
        )
    )


def reschedule(dispatch_id: Any, instance_id: str, error: str) -> int:
    dispatch = TaskWorkflowDispatch.objects.unscoped().get(id=dispatch_id)
    delay = random.uniform(1.0, 2.0 ** min(dispatch.attempt_count, 8))
    return (
        TaskWorkflowDispatch.objects.unscoped()
        .filter(id=dispatch_id, claimed_by=instance_id, status=TaskWorkflowDispatch.Status.CLAIMED)
        .update(
            status=TaskWorkflowDispatch.Status.PENDING,
            next_attempt_at=django_timezone.now() + timedelta(seconds=delay),
            last_error=error[:2000],
            claimed_by="",
            lease_expires_at=None,
        )
    )


def release_claims(instance_id: str) -> int:
    return (
        TaskWorkflowDispatch.objects.unscoped()
        .filter(claimed_by=instance_id, status=TaskWorkflowDispatch.Status.CLAIMED)
        .update(status=TaskWorkflowDispatch.Status.PENDING, claimed_by="", lease_expires_at=None)
    )


def mark_dead(dispatch_id: Any, instance_id: str, error: str, reason: str = "payload") -> int:
    with transaction.atomic():
        dispatch = (
            TaskWorkflowDispatch.objects.unscoped().select_for_update().select_related("task_run").get(id=dispatch_id)
        )
        if dispatch.claimed_by != instance_id or dispatch.status != TaskWorkflowDispatch.Status.CLAIMED:
            return 0
        dispatch.status = TaskWorkflowDispatch.Status.DEAD
        dispatch.last_error = error[:2000]
        dispatch.claimed_by = ""
        dispatch.lease_expires_at = None
        dispatch.save(update_fields=["status", "last_error", "claimed_by", "lease_expires_at", "updated_at"])
        WORKFLOW_DISPATCH_DEAD_TOTAL.labels(kind=dispatch.dispatch_kind, reason=reason).inc()
        run = dispatch.task_run
        if dispatch.dispatch_kind == TaskWorkflowDispatch.Kind.RESTART:
            try:
                _, snapshot = parse_restart_payload(dispatch.payload)
            except (KeyError, TypeError, ValueError):
                from products.tasks.backend.temporal.client import _terminalize_unstarted_task_run  # noqa: PLC0415

                transaction.on_commit(lambda: _terminalize_unstarted_task_run(str(run.id), error[:2000]))
                return 1
            run.status = snapshot.status
            run.environment = snapshot.environment
            run.completed_at = datetime.fromisoformat(snapshot.completed_at) if snapshot.completed_at else None
            run.queued_at = datetime.fromisoformat(snapshot.queued_at) if snapshot.queued_at else None
            run.restore_cloud_resume_state(snapshot.state)
            run.error_message = "Failed to start cloud workflow"
        else:
            from products.tasks.backend.temporal.client import _terminalize_unstarted_task_run  # noqa: PLC0415

            execute_after_commit(lambda: _terminalize_unstarted_task_run(str(run.id), error[:2000]))
            return 1
        run.save(
            update_fields=[
                "status",
                "environment",
                "completed_at",
                "queued_at",
                "state",
                "error_message",
                "updated_at",
            ]
        )
        execute_after_commit(run.publish_stream_state_event)
        return 1


def resolve_ineligible(dispatch_id: Any, instance_id: str) -> int:
    updated = mark_accepted(dispatch_id, instance_id)
    if updated:
        TaskWorkflowDispatch.objects.unscoped().filter(id=dispatch_id).update(last_error="resolved: run left QUEUED")
    return updated


def renew_leases_in_worker_thread(instance_id: str, dispatch_ids: list[Any], lease: timedelta) -> int:
    """Renew leases without retaining a connection owned by the shared thread pool."""
    close_old_connections()
    try:
        return renew_leases(instance_id, dispatch_ids, lease)
    finally:
        close_old_connections()


def enqueue_or_start_workflow(
    task_run: TaskRun,
    *,
    options: WorkflowDispatchOptions,
    start_workflow: Callable[..., None] | None = None,
) -> None:
    if start_workflow is None:
        from products.tasks.backend.temporal.client import execute_task_processing_workflow

        start_workflow = execute_task_processing_workflow

    workflow_id = TaskRun.get_workflow_id(str(task_run.task_id), str(task_run.id), options.workflow_id_prefix)
    if options.workflow_id_prefix:
        TaskRun.update_state_atomic(task_run.id, updates={"workflow_id": workflow_id})
        task_run.state = {**(task_run.state or {}), "workflow_id": workflow_id}
    if settings.TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED:
        if transaction.get_connection().in_atomic_block:
            create_dispatch(task_run, TaskWorkflowDispatch.Kind.CREATE, build_create_payload(options), workflow_id)
        else:
            with transaction.atomic():
                locked_run = TaskRun.objects.select_for_update().get(id=task_run.id)
                create_dispatch(
                    locked_run, TaskWorkflowDispatch.Kind.CREATE, build_create_payload(options), workflow_id
                )
        return

    def start_synchronously() -> None:
        observe_task_run_dispatch_callback(task_run, phase="fired")
        workflow_kwargs: dict[str, Any] = {
            "task_id": str(task_run.task_id),
            "run_id": str(task_run.id),
            "team_id": task_run.team_id,
            "user_id": options.user_id,
            "posthog_mcp_scopes": options.posthog_mcp_scopes,
        }
        if not options.create_pr:
            workflow_kwargs["create_pr"] = False
        if options.slack_thread_context is not None:
            workflow_kwargs["slack_thread_context"] = options.slack_thread_context
        if options.prewarmed:
            workflow_kwargs["prewarmed"] = True
        if options.workflow_id_prefix is not None:
            workflow_kwargs["workflow_id_prefix"] = options.workflow_id_prefix
        if options.initial_message is not None:
            workflow_kwargs["initial_message"] = options.initial_message
        if options.skip_user_check:
            workflow_kwargs["skip_user_check"] = True
        start_workflow(**workflow_kwargs)

    execute_after_commit(start_synchronously)


def dispatch_task_processing_workflow(
    task_id: str,
    run_id: str,
    team_id: int,
    user_id: int | None = None,
    create_pr: bool = True,
    slack_thread_context: "SlackThreadContextLike | dict[str, Any] | None" = None,
    skip_user_check: bool = False,
    posthog_mcp_scopes: PosthogMcpScopes = "read_only",
) -> None:
    """Outbox-aware drop-in for ``execute_task_processing_workflow`` when the caller did not create the run itself."""
    if slack_thread_context is None or isinstance(slack_thread_context, dict):
        normalized_context = slack_thread_context
    else:
        normalized_context = slack_thread_context.to_dict()
    task_run = TaskRun.objects.select_related("task", "task__team", "task__created_by").get(
        id=run_id, task_id=task_id, team_id=team_id
    )
    enqueue_or_start_workflow(
        task_run,
        options=WorkflowDispatchOptions(
            user_id=user_id,
            create_pr=create_pr,
            slack_thread_context=normalized_context,
            posthog_mcp_scopes=posthog_mcp_scopes,
            skip_user_check=skip_user_check,
        ),
    )
