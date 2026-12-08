from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

import structlog

from posthog.storage import object_storage

from products.tasks.backend.models import Task, TaskRun, team_task_artifacts_s3_prefix
from products.tasks.backend.redis import get_tasks_cache

STAGED_TASK_ARTIFACT_CACHE_TTL_SECONDS = 24 * 60 * 60
RUN_ARTIFACT_TTL_DAYS = "30"
STAGED_ARTIFACT_TTL_DAYS = "1"

logger = structlog.get_logger(__name__)


def get_safe_artifact_name(name: str) -> str:
    return os.path.basename(name).strip() or "artifact"


def build_task_staged_artifact_cache_key(task_id: str, artifact_id: str) -> str:
    return f"tasks:staged_artifact:{task_id}:{artifact_id}"


def build_task_staged_artifact_storage_path(task: Task, artifact_id: str, name: str) -> str:
    safe_name = get_safe_artifact_name(name)
    return f"{team_task_artifacts_s3_prefix(task.team_id)}task_{task.id}/staged/{artifact_id}/{safe_name}"


def build_task_run_artifact_storage_path(task_run: TaskRun, artifact_id: str, name: str) -> str:
    safe_name = get_safe_artifact_name(name)
    return f"{task_run.get_artifact_s3_prefix()}/{artifact_id}_{safe_name}"


def build_task_artifact_entry(
    *,
    artifact_id: str,
    name: str,
    artifact_type: str,
    source: str,
    size: int | None,
    content_type: str,
    storage_path: str,
    metadata: dict[str, Any] | None = None,
    uploaded_at: str | None = None,
) -> dict[str, Any]:
    artifact_entry: dict[str, Any] = {
        "id": artifact_id,
        "name": name,
        "type": artifact_type,
        "source": source,
        "size": size,
        "content_type": content_type,
        "storage_path": storage_path,
        "uploaded_at": uploaded_at or timezone.now().isoformat(),
    }
    if metadata:
        artifact_entry["metadata"] = metadata
    return artifact_entry


def cache_task_staged_artifact(task: Task, artifact: dict[str, Any]) -> None:
    artifact_id = str(artifact["id"])
    get_tasks_cache().set(
        build_task_staged_artifact_cache_key(str(task.id), artifact_id),
        artifact,
        timeout=STAGED_TASK_ARTIFACT_CACHE_TTL_SECONDS,
    )


def get_task_staged_artifacts(task: Task, artifact_ids: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    artifacts: list[dict[str, Any]] = []
    missing_ids: list[str] = []

    for artifact_id in artifact_ids:
        cache_key = build_task_staged_artifact_cache_key(str(task.id), artifact_id)
        artifact = get_tasks_cache().get(cache_key)
        if not isinstance(artifact, dict):
            missing_ids.append(artifact_id)
            continue
        artifacts.append(artifact)

    return artifacts, missing_ids


def get_task_run_artifacts_by_id(task_run: TaskRun, artifact_ids: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    artifacts_by_id = {
        str(artifact.get("id")): artifact
        for artifact in (task_run.artifacts or [])
        if isinstance(artifact, dict) and artifact.get("id")
    }

    resolved_artifacts: list[dict[str, Any]] = []
    missing_ids: list[str] = []
    for artifact_id in artifact_ids:
        artifact = artifacts_by_id.get(artifact_id)
        if artifact is None:
            missing_ids.append(artifact_id)
            continue
        resolved_artifacts.append(artifact)

    return resolved_artifacts, missing_ids


def staged_artifacts_expire_by(artifacts: list[dict], scheduled_at: datetime) -> bool:
    for artifact in artifacts:
        stored_object = object_storage.head_object_strict(str(artifact["storage_path"]))
        uploaded_at = stored_object.get("LastModified") if stored_object else None
        if (
            not isinstance(uploaded_at, datetime)
            or timezone.is_naive(uploaded_at)
            or scheduled_at >= uploaded_at + timedelta(days=int(RUN_ARTIFACT_TTL_DAYS))
        ):
            return True
    return False


def tag_task_artifact(storage_path: str, *, ttl_days: str, team_id: int, raise_on_error: bool = False) -> None:
    try:
        object_storage.tag(
            storage_path,
            {
                "ttl_days": ttl_days,
                "team_id": str(team_id),
            },
        )
    except Exception as exc:
        logger.warning(
            "task_artifact.tag_failed",
            storage_path=storage_path,
            ttl_days=ttl_days,
            team_id=team_id,
            error=str(exc),
        )
        if raise_on_error:
            raise


def prepare_scheduled_artifacts(run: TaskRun, artifacts: list[dict], artifact_ids: list[str]) -> None:
    try:
        for artifact in artifacts:
            tag_task_artifact(
                str(artifact["storage_path"]),
                ttl_days=RUN_ARTIFACT_TTL_DAYS,
                team_id=run.team_id,
                raise_on_error=True,
            )
        with transaction.atomic():
            current = (
                TaskRun.objects.select_for_update()
                .values("artifacts", "state", "status")
                .get(id=run.id, team_id=run.team_id)
            )
            if current["status"] != TaskRun.Status.NOT_STARTED or "pending_artifact_retention" not in current["state"]:
                raise ValueError("Scheduled attachment preparation is no longer active")
            manifest = list(current["artifacts"] or [])
            for artifact in artifacts:
                if not any(
                    item.get("id") == artifact["id"] or item.get("storage_path") == artifact["storage_path"]
                    for item in manifest
                ):
                    manifest.append(dict(artifact))
            run.artifacts = manifest
            run.save(update_fields=["artifacts", "updated_at"])
            run.state = TaskRun.update_state_atomic(run.id, remove_keys=["pending_artifact_retention"])
            cache_keys = [
                build_task_staged_artifact_cache_key(str(run.task_id), artifact_id) for artifact_id in artifact_ids
            ]
            transaction.on_commit(lambda: get_tasks_cache().delete_many(cache_keys), robust=True)
    except Exception:
        run.mark_failed(
            "Couldn't prepare scheduled attachments. Try again.", expected_status=TaskRun.Status.NOT_STARTED
        )
        raise
