from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import QuerySet

import structlog

from posthog.dataclasses import frozen

from products.tasks.backend.constants import DEFAULT_RESUME_SNAPSHOT_TTL_DAYS, SNAPSHOT_PENDING_DELETE_STATE_KEY
from products.tasks.backend.facade.contracts import StaleResumeSnapshotCleanup
from products.tasks.backend.facade.profiles import find_task_profile
from products.tasks.backend.logic.services.sandbox import get_sandbox_class
from products.tasks.backend.models import Task, TaskRun

logger = structlog.get_logger(__name__)

RESUME_SNAPSHOT_STATE_KEYS = ("snapshot_external_id", "snapshot_kind", "snapshot_mount_path", "snapshot_expires_at")
LIVE_RUN_STATUSES = (TaskRun.Status.NOT_STARTED, TaskRun.Status.QUEUED, TaskRun.Status.IN_PROGRESS)


@frozen
class TaskRunSnapshot:
    run_id: UUID
    is_live: bool
    updated_at: datetime
    snapshot_external_id: str | None
    snapshot_expires_at: datetime | None = None


@frozen
class SnapshotRetention:
    stale_before: datetime
    unexpired_at: datetime | None


@frozen
class StaleSnapshots:
    run_ids: tuple[UUID, ...]
    snapshot_external_ids: tuple[str, ...]


def _keeps_task_snapshots(run: TaskRunSnapshot, retention: SnapshotRetention) -> bool:
    if run.is_live or run.updated_at >= retention.stale_before:
        return True
    return (
        retention.unexpired_at is not None
        and run.snapshot_expires_at is not None
        and run.snapshot_expires_at > retention.unexpired_at
    )


def select_stale_snapshots(
    task_runs: Sequence[TaskRunSnapshot], *, retention: SnapshotRetention
) -> StaleSnapshots | None:
    # A snapshot may depend on the one its sandbox was restored from, so a task's snapshots are deleted together.
    if any(_keeps_task_snapshots(run, retention) for run in task_runs):
        return None
    run_ids: list[UUID] = []
    snapshot_external_ids: dict[str, None] = {}
    for run in task_runs:
        if run.snapshot_external_id is not None:
            run_ids.append(run.run_id)
            snapshot_external_ids[run.snapshot_external_id] = None
    if not run_ids:
        return None
    return StaleSnapshots(run_ids=tuple(run_ids), snapshot_external_ids=tuple(snapshot_external_ids))


def _team_runs(team_id: int | None) -> QuerySet[TaskRun]:
    return TaskRun.objects.all() if team_id is None else TaskRun.objects.filter(team_id=team_id)


def _tasks_with_snapshots(team_id: int | None) -> list[UUID]:
    runs = _team_runs(team_id).filter(state__snapshot_external_id__isnull=False)
    return list(runs.order_by().values_list("task_id", flat=True).distinct())


def _task_runs(task_id: UUID, *, lock: bool) -> list[TaskRunSnapshot]:
    runs = TaskRun.objects.filter(task_id=task_id)
    if lock:
        runs = runs.select_for_update()
    return [
        TaskRunSnapshot(
            run_id=run_id,
            is_live=status in LIVE_RUN_STATUSES,
            updated_at=updated_at,
            snapshot_external_id=snapshot_external_id
            if isinstance(snapshot_external_id, str) and snapshot_external_id
            else None,
            snapshot_expires_at=datetime.fromisoformat(snapshot_expires_at)
            if isinstance(snapshot_expires_at, str)
            else None,
        )
        for run_id, status, updated_at, snapshot_external_id, snapshot_expires_at in runs.values_list(
            "id", "status", "updated_at", "state__snapshot_external_id", "state__snapshot_expires_at"
        )
    ]


def _lock_task_against_new_runs(task_id: UUID) -> None:
    Task.objects.select_for_update().filter(id=task_id).values_list("id", flat=True).first()


def _retention(task_id: UUID, *, now: datetime, older_than_days: int | None) -> SnapshotRetention:
    if older_than_days is not None:
        return SnapshotRetention(stale_before=now - timedelta(days=older_than_days), unexpired_at=None)
    profile = find_task_profile(Task.objects.filter(id=task_id).values_list("profile", flat=True).first())
    ttl_days = profile.resume_snapshot_ttl_days if profile is not None else DEFAULT_RESUME_SNAPSHOT_TTL_DAYS
    return SnapshotRetention(stale_before=now - timedelta(days=ttl_days), unexpired_at=now)


def _stale_snapshots(task_id: UUID, *, now: datetime, older_than_days: int | None, lock: bool) -> StaleSnapshots | None:
    return select_stale_snapshots(
        _task_runs(task_id, lock=lock), retention=_retention(task_id, now=now, older_than_days=older_than_days)
    )


def _write_state_without_save_signals(run_id: UUID, state: dict) -> None:
    TaskRun.objects.filter(id=run_id).update(state=state)


def _move_snapshots_to_pending_delete(run_ids: Sequence[UUID]) -> None:
    for run_id, state in TaskRun.objects.filter(id__in=run_ids).values_list("id", "state"):
        kept = {key: value for key, value in (state or {}).items() if key not in RESUME_SNAPSHOT_STATE_KEYS}
        _write_state_without_save_signals(
            run_id, {**kept, SNAPSHOT_PENDING_DELETE_STATE_KEY: (state or {}).get("snapshot_external_id")}
        )


def mark_stale_snapshots_for_delete(task_id: UUID, *, now: datetime, older_than_days: int | None) -> tuple[str, ...]:
    with transaction.atomic():
        _lock_task_against_new_runs(task_id)
        stale = _stale_snapshots(task_id, now=now, older_than_days=older_than_days, lock=True)
        if stale is None:
            return ()
        _move_snapshots_to_pending_delete(stale.run_ids)
        return stale.snapshot_external_ids


def _pending_delete_runs(team_id: int | None) -> QuerySet[TaskRun]:
    return _team_runs(team_id).filter(state__snapshot_pending_delete_external_id__isnull=False)


def _forget_deleted_snapshot(snapshot_external_id: str) -> None:
    with transaction.atomic():
        runs = TaskRun.objects.select_for_update().filter(
            state__snapshot_pending_delete_external_id=snapshot_external_id
        )
        for run_id, state in runs.values_list("id", "state"):
            _write_state_without_save_signals(
                run_id, {key: value for key, value in state.items() if key != SNAPSHOT_PENDING_DELETE_STATE_KEY}
            )


def _delete_pending_snapshots(team_id: int | None) -> tuple[str, ...]:
    pending = _pending_delete_runs(team_id).values_list("state__snapshot_pending_delete_external_id", flat=True)
    failed: list[str] = []
    for snapshot_external_id in dict.fromkeys(pending):
        try:
            get_sandbox_class().delete_snapshot(snapshot_external_id)
        except Exception:
            logger.exception("resume_snapshot_delete_failed", snapshot_external_id=snapshot_external_id)
            failed.append(snapshot_external_id)
            continue
        _forget_deleted_snapshot(snapshot_external_id)
    return tuple(failed)


def delete_stale_resume_snapshots(
    *, now: datetime, older_than_days: int | None, team_id: int | None, dry_run: bool
) -> StaleResumeSnapshotCleanup:
    stale_tasks: set[UUID] = set()
    snapshot_external_ids: set[str] = set()
    for task_id in _tasks_with_snapshots(team_id):
        if dry_run:
            stale = _stale_snapshots(task_id, now=now, older_than_days=older_than_days, lock=False)
            found = stale.snapshot_external_ids if stale is not None else ()
        else:
            found = mark_stale_snapshots_for_delete(task_id, now=now, older_than_days=older_than_days)
        if found:
            stale_tasks.add(task_id)
            snapshot_external_ids.update(found)
    pending = _pending_delete_runs(team_id).values_list("task_id", "state__snapshot_pending_delete_external_id")
    for task_id, snapshot_external_id in pending:
        stale_tasks.add(task_id)
        snapshot_external_ids.add(snapshot_external_id)
    failed = () if dry_run else _delete_pending_snapshots(team_id)
    return StaleResumeSnapshotCleanup(
        task_count=len(stale_tasks),
        snapshot_count=len(snapshot_external_ids),
        failed_snapshot_external_ids=failed,
    )
