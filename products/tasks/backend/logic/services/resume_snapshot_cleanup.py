from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from datetime import datetime
from uuid import UUID

from django.db import transaction

from posthog.dataclasses import frozen

from products.tasks.backend.facade.contracts import StaleResumeSnapshotCleanup
from products.tasks.backend.logic.services.sandbox import get_sandbox_class
from products.tasks.backend.models import TaskRun

RESUME_SNAPSHOT_STATE_KEYS = ("snapshot_external_id", "snapshot_kind", "snapshot_mount_path", "snapshot_expires_at")
LIVE_RUN_STATUSES = (TaskRun.Status.NOT_STARTED, TaskRun.Status.QUEUED, TaskRun.Status.IN_PROGRESS)


@frozen
class SnapshotRun:
    run_id: UUID
    task_id: UUID
    is_live: bool
    updated_at: datetime
    snapshot_external_id: str


@frozen
class TaskSnapshots:
    task_id: UUID
    run_ids: tuple[UUID, ...]
    snapshot_external_ids: tuple[str, ...]


def select_stale_task_snapshots(runs: Iterable[SnapshotRun], *, cutoff: datetime) -> list[TaskSnapshots]:
    runs_by_task: dict[UUID, list[SnapshotRun]] = defaultdict(list)
    for run in runs:
        runs_by_task[run.task_id].append(run)
    # A snapshot may depend on the one its sandbox was restored from, so a task's snapshots are deleted together.
    return [
        TaskSnapshots(
            task_id=task_id,
            run_ids=tuple(run.run_id for run in task_runs),
            snapshot_external_ids=tuple(dict.fromkeys(run.snapshot_external_id for run in task_runs)),
        )
        for task_id, task_runs in runs_by_task.items()
        if all(not run.is_live and run.updated_at < cutoff for run in task_runs)
    ]


def find_stale_task_snapshots(*, cutoff: datetime, team_id: int | None = None) -> list[TaskSnapshots]:
    runs = TaskRun.objects.filter(state__snapshot_external_id__isnull=False)
    if team_id is not None:
        runs = runs.filter(team_id=team_id)
    rows = runs.values_list("id", "task_id", "status", "updated_at", "state__snapshot_external_id")
    return select_stale_task_snapshots(
        (
            SnapshotRun(
                run_id=run_id,
                task_id=task_id,
                is_live=status in LIVE_RUN_STATUSES,
                updated_at=updated_at,
                snapshot_external_id=snapshot_external_id,
            )
            for run_id, task_id, status, updated_at, snapshot_external_id in rows.iterator(chunk_size=1000)
            if isinstance(snapshot_external_id, str) and snapshot_external_id
        ),
        cutoff=cutoff,
    )


def forget_deleted_snapshots(run_id: UUID, deleted_snapshot_external_ids: Collection[str]) -> None:
    with transaction.atomic():
        run = TaskRun.objects.select_for_update().only("id", "state").filter(id=run_id).first()
        if run is None or (run.state or {}).get("snapshot_external_id") not in deleted_snapshot_external_ids:
            return
        # A model save would send the completion signal again and move updated_at on an old run.
        TaskRun.objects.filter(id=run_id).update(
            state={key: value for key, value in run.state.items() if key not in RESUME_SNAPSHOT_STATE_KEYS}
        )


def delete_task_snapshots(task_snapshots: TaskSnapshots, *, delete_snapshot: Callable[[str], None]) -> None:
    for snapshot_external_id in task_snapshots.snapshot_external_ids:
        delete_snapshot(snapshot_external_id)
    for run_id in task_snapshots.run_ids:
        forget_deleted_snapshots(run_id, task_snapshots.snapshot_external_ids)


def delete_stale_resume_snapshots(
    *, cutoff: datetime, team_id: int | None, dry_run: bool
) -> StaleResumeSnapshotCleanup:
    stale = find_stale_task_snapshots(cutoff=cutoff, team_id=team_id)
    if not dry_run:
        delete_snapshot = get_sandbox_class().delete_snapshot
        for task_snapshots in stale:
            delete_task_snapshots(task_snapshots, delete_snapshot=delete_snapshot)
    return StaleResumeSnapshotCleanup(
        task_count=len(stale),
        snapshot_count=sum(len(task_snapshots.snapshot_external_ids) for task_snapshots in stale),
    )
