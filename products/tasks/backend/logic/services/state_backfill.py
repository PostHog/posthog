import time
from collections.abc import Iterator
from uuid import UUID

from django.db.models import Q, QuerySet
from django.db.models.fields.json import KeyTextTransform

from products.tasks.backend.facade.contracts import TaskBackfillBatch
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY

_MAX_BATCH_SIZE = 5000
_VERSION_IN_STATE = KeyTextTransform(TASK_OWNERSHIP_VERSION_STATE_KEY, "state")
_COLUMN_BEHIND_STATE = Q(stored_ownership_version__isnull=True) | ~Q(stored_ownership_version=_VERSION_IN_STATE)


def _task_id_pages(*, team_id: int | None, batch_size: int, after: str | None) -> Iterator[list[UUID]]:
    limit = min(max(batch_size, 1), _MAX_BATCH_SIZE)
    cursor_id = after or str(UUID(int=0))
    while True:
        tasks = Task.objects.filter(id__gt=cursor_id)
        if team_id is not None:
            tasks = tasks.filter(team_id=team_id)
        task_ids = list(tasks.order_by("id").values_list("id", flat=True)[:limit])
        if not task_ids:
            return
        cursor_id = str(task_ids[-1])
        yield task_ids


def _handed_off(task_ids: list[UUID]) -> QuerySet[Task]:
    return Task.objects.filter(pk__in=task_ids, state__has_key=TASK_OWNERSHIP_VERSION_STATE_KEY)


def _with_column_behind_state(task_ids: list[UUID]) -> QuerySet[Task]:
    return _handed_off(task_ids).filter(_COLUMN_BEHIND_STATE)


def _store_ownership_version(task_ids: list[UUID]) -> int:
    filled = _with_column_behind_state(task_ids).update(stored_ownership_version=_VERSION_IN_STATE)
    TaskRun.objects.filter(
        _COLUMN_BEHIND_STATE,
        task_id__in=_handed_off(task_ids).values("id"),
        state__has_key=TASK_OWNERSHIP_VERSION_STATE_KEY,
    ).update(stored_ownership_version=_VERSION_IN_STATE)
    return filled


def backfill_task_ownership_version(
    *,
    team_id: int | None = None,
    batch_size: int = 1000,
    after: str | None = None,
    dry_run: bool = False,
    sleep_seconds: float = 0.0,
) -> Iterator[TaskBackfillBatch]:
    for task_ids in _task_id_pages(team_id=team_id, batch_size=batch_size, after=after):
        filled = _with_column_behind_state(task_ids).count() if dry_run else _store_ownership_version(task_ids)
        yield TaskBackfillBatch(tasks=filled, cursor=str(task_ids[-1]))
        if sleep_seconds:
            time.sleep(sleep_seconds)
