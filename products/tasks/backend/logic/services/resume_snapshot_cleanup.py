from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from django.db import transaction

import structlog

from posthog.dataclasses import frozen

from products.tasks.backend.facade.contracts import StaleResumeSnapshotCleanup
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


@frozen
class StaleSnapshots:
    run_ids: tuple[UUID, ...]
    snapshot_external_ids: tuple[str, ...]


def select_stale_snapshots(task_runs: Sequence[TaskRunSnapshot], *, cutoff: datetime) -> StaleSnapshots | None:
    # A snapshot may depend on the one its sandbox was restored from, so a task's snapshots are deleted together.
    if any(run.is_live or run.updated_at >= cutoff for run in task_runs):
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


def _tasks_with_snapshots(team_id: int | None) -> list[UUID]:
    runs = TaskRun.objects.filter(state__snapshot_external_id__isnull=False)
    if team_id is not None:
        runs = runs.filter(team_id=team_id)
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
        )
        for run_id, status, updated_at, snapshot_external_id in runs.values_list(
            "id", "status", "updated_at", "state__snapshot_external_id"
        )
    ]


def _lock_task_against_new_runs(task_id: UUID) -> bool:
    return Task.objects.select_for_update().filter(id=task_id).values_list("id", flat=True).first() is not None


def _clear_snapshot_state_without_save_signals(run_ids: Sequence[UUID]) -> None:
    for run_id, state in TaskRun.objects.filter(id__in=run_ids).values_list("id", "state"):
        TaskRun.objects.filter(id=run_id).update(
            state={key: value for key, value in (state or {}).items() if key not in RESUME_SNAPSHOT_STATE_KEYS}
        )


def forget_stale_snapshots(task_id: UUID, *, cutoff: datetime) -> tuple[str, ...]:
    with transaction.atomic():
        if not _lock_task_against_new_runs(task_id):
            return ()
        stale = select_stale_snapshots(_task_runs(task_id, lock=True), cutoff=cutoff)
        if stale is None:
            return ()
        _clear_snapshot_state_without_save_signals(stale.run_ids)
        return stale.snapshot_external_ids


def delete_stale_resume_snapshots(
    *, cutoff: datetime, team_id: int | None, dry_run: bool
) -> StaleResumeSnapshotCleanup:
    task_count = 0
    snapshot_count = 0
    failed: list[str] = []
    for task_id in _tasks_with_snapshots(team_id):
        if dry_run:
            stale = select_stale_snapshots(_task_runs(task_id, lock=False), cutoff=cutoff)
            snapshot_external_ids = stale.snapshot_external_ids if stale is not None else ()
        else:
            snapshot_external_ids = forget_stale_snapshots(task_id, cutoff=cutoff)
            for snapshot_external_id in snapshot_external_ids:
                try:
                    get_sandbox_class().delete_snapshot(snapshot_external_id)
                except Exception:
                    logger.exception("resume_snapshot_delete_failed", snapshot_external_id=snapshot_external_id)
                    failed.append(snapshot_external_id)
        if snapshot_external_ids:
            task_count += 1
            snapshot_count += len(snapshot_external_ids)
    return StaleResumeSnapshotCleanup(
        task_count=task_count, snapshot_count=snapshot_count, failed_snapshot_external_ids=tuple(failed)
    )
