import itertools
from collections.abc import Callable, Iterable
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q

from posthog.storage import object_storage

from products.posthog_ai.backend.task_ownership import soft_delete_conversations_for_task
from products.tasks.backend.logic.services.agent_memory import team_memory_prefix
from products.tasks.backend.models import (
    Task,
    TaskArtifact,
    TaskRun,
    TaskSearchDocument,
    TaskSession,
    TaskThreadMessage,
    organization_task_sessions_s3_prefix,
    task_sessions_s3_prefix,
    team_task_artifacts_s3_prefix,
    team_task_logs_s3_prefix,
)

DELETE_BATCH_KEYS_MAX = 1000


class TaskStorageDeletionError(Exception):
    pass


def delete_task_storage(team_id: int, organization_id: UUID, task_id: UUID) -> None:
    prefixes = (
        f"{team_task_logs_s3_prefix(team_id)}task_{task_id}/",
        f"{team_task_artifacts_s3_prefix(team_id)}task_{task_id}/",
        task_sessions_s3_prefix(organization_id, task_id),
    )
    _delete_prefixes(prefixes, should_stop=lambda: False)


def purge_hog_tasks(team_id: int, task_ids: set[UUID], *, run_ids: set[UUID]) -> bool:
    with transaction.atomic():
        run_task_ids = TaskRun.objects.filter(team_id=team_id, id__in=run_ids).values("task_id")
        tasks = list(
            Task.objects.select_for_update(of=("self",))
            .select_related("team")
            .filter(Q(pk__in=task_ids) | Q(pk__in=run_task_ids), team_id=team_id, origin_product="hogs")
            .order_by("pk")
        )
        task_ids = {task.pk for task in tasks}
        runs = TaskRun.objects.filter(team_id=team_id, task_id__in=task_ids)
        if any(not run.is_terminal for run in runs.select_for_update().order_by("pk").only("status")):
            return False
        for task in tasks:
            if not task.deleted:
                task.soft_delete()
            soft_delete_conversations_for_task(task.pk)
        Task.objects.filter(team_id=team_id, pk__in=task_ids).update(
            title="", description="", state={}, options=None, json_schema=None, status_detail=None, ci_prompt=None
        )
        runs.update(
            state={}, output=None, artifacts=[], error_message=None, imported_mcp_servers=None, relayed_mcp_servers=None
        )
        TaskThreadMessage.objects.for_team(team_id).filter(task_id__in=task_ids).delete()
        TaskArtifact.objects.for_team(team_id).filter(task_id__in=task_ids).delete()
        TaskSearchDocument.objects.for_team(team_id).filter(task_id__in=task_ids).delete()
        TaskSession.objects.for_team(team_id).filter(task_id__in=task_ids).delete()
    for task in tasks:
        delete_task_storage(team_id, task.team.organization_id, task.pk)
    return True


def delete_team_storage(team_id: int, *, should_stop: Callable[[], bool]) -> int:
    prefixes = (team_task_logs_s3_prefix(team_id), team_task_artifacts_s3_prefix(team_id), team_memory_prefix(team_id))
    return _delete_prefixes(prefixes, should_stop=should_stop)


def delete_team_task_session_storage_page(
    team_ids: list[int], *, after_task_id: str | None, limit: int, should_stop: Callable[[], bool]
) -> str | None:
    assert limit > 0
    tasks = Task.objects.filter(Exists(TaskRun.objects.filter(task_id=OuterRef("id"))), team_id__in=team_ids)
    if after_task_id is not None:
        tasks = tasks.filter(id__gt=after_task_id)
    rows = list(tasks.values_list("team__organization_id", "id").order_by("id")[:limit])
    if not rows:
        return None
    prefixes = (task_sessions_s3_prefix(organization_id, task_id) for organization_id, task_id in rows)
    _delete_prefixes(prefixes, should_stop=should_stop)
    if should_stop():
        raise TaskStorageDeletionError(f"Stopped before every task session after {after_task_id} was deleted")
    _, last_task_id = rows[-1]
    return str(last_task_id)


def delete_organization_storage(organization_id: UUID | str, *, should_stop: Callable[[], bool]) -> int:
    return _delete_prefixes((organization_task_sessions_s3_prefix(organization_id),), should_stop=should_stop)


def _delete_prefixes(prefixes: Iterable[str], *, should_stop: Callable[[], bool]) -> int:
    assert DELETE_BATCH_KEYS_MAX > 0
    assert DELETE_BATCH_KEYS_MAX <= 1000
    if not settings.OBJECT_STORAGE_ENABLED:
        return 0

    deleted_count = 0
    for prefix in prefixes:
        assert prefix.endswith("/")
        keys = object_storage.iter_keys(prefix, page_size=DELETE_BATCH_KEYS_MAX)
        for batch in itertools.batched(keys, DELETE_BATCH_KEYS_MAX, strict=False):
            if should_stop():
                return deleted_count
            assert all(key.startswith(prefix) for key in batch)
            failed_keys = object_storage.delete_objects(list(batch))
            if failed_keys:
                raise TaskStorageDeletionError(
                    f"{len(failed_keys)} of {len(batch)} objects under {prefix} could not be deleted"
                )
            deleted_count += len(batch)
    return deleted_count
