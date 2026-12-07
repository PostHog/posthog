from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from unittest.mock import patch

from django.core.cache import BaseCache
from django.utils import timezone

from posthog.models import Team, User

from products.tasks.backend import push_dispatcher
from products.tasks.backend.logic.services import model_catalogue
from products.tasks.backend.models import SandboxSession, TaskArtifact, TaskPresence, TaskRun
from products.tasks.backend.push_dispatcher import notify_task_pull_request_outcome
from products.tasks.backend.redis import get_tasks_cache

if TYPE_CHECKING:
    from posthog.temporal.oauth import PosthogMcpScopes

__all__ = [
    "complete_task_run",
    "mock_gateway_model_listing",
    "create_completed_task_sandbox_session",
    "create_task_artifact",
    "create_task_presence",
    "create_task_run_oauth_access_token",
    "notify_task_pull_request_outcome",
    "notify_task_run_awaiting_input",
    "notify_task_run_cancelled",
    "notify_task_run_completed",
    "notify_task_run_failed",
    "notify_task_run_turn_completed",
    "tasks_cache",
    "run_task_tool",
]


@contextmanager
def mock_gateway_model_listing(models: tuple[model_catalogue.GatewayModel, ...]) -> Iterator[None]:
    with patch.object(model_catalogue, "list_gateway_models", return_value=models):
        yield


def complete_task_run(*, team_id: int, run_id: UUID | str, output: dict) -> None:
    updated = TaskRun.objects.filter(team_id=team_id, pk=run_id).update(status=TaskRun.Status.COMPLETED, output=output)
    assert updated == 1


def create_completed_task_sandbox_session(*, team_id: int, task_run_id: UUID, duration: timedelta) -> UUID:
    ended_at = timezone.now()
    return (
        SandboxSession.objects.for_team(team_id)
        .create(
            team_id=team_id,
            task_run_id=task_run_id,
            sandbox_id="test-compute-session",
            cpu_cores=1,
            memory_gb=1,
            cpu_request_cores=1,
            memory_request_mb=1024,
            ttl_seconds=int(duration.total_seconds()),
            created_at=ended_at - duration,
            ttl_expires_at=ended_at,
            ended_at=ended_at,
        )
        .id
    )


def create_task_artifact(*, team_id: int, task_id: UUID, task_run_id: UUID, name: str) -> UUID:
    return (
        TaskArtifact.objects.for_team(team_id)
        .create(
            team_id=team_id,
            task_id=task_id,
            task_run_id=task_run_id,
            name=name,
            artifact_type=TaskArtifact.ArtifactType.DOCUMENT,
            adapter=TaskArtifact.Adapter.DOCUMENT_CONNECTOR,
        )
        .id
    )


def create_task_presence(
    *, team_id: int, task_id: UUID, user_id: int, push_token_id: UUID, expires_at: datetime
) -> UUID:
    return (
        TaskPresence.objects.for_team(team_id)
        .create(
            team_id=team_id,
            task_id=task_id,
            user_id=user_id,
            push_token_id=push_token_id,
            expires_at=expires_at,
        )
        .id
    )


def _task_run(task_run_id: str, team_id: int) -> TaskRun:
    return TaskRun.objects.select_related("task").get(id=task_run_id, team_id=team_id)


def notify_task_run_completed(*, task_run_id: str, team_id: int) -> None:
    push_dispatcher.notify_task_run_completed(_task_run(task_run_id, team_id))


def notify_task_run_failed(*, task_run_id: str, team_id: int) -> None:
    push_dispatcher.notify_task_run_failed(_task_run(task_run_id, team_id))


def notify_task_run_cancelled(*, task_run_id: str, team_id: int) -> None:
    push_dispatcher.notify_task_run_cancelled(_task_run(task_run_id, team_id))


def notify_task_run_awaiting_input(*, task_run_id: str, team_id: int) -> None:
    push_dispatcher.notify_task_run_awaiting_input(_task_run(task_run_id, team_id))


def notify_task_run_turn_completed(*, task_run_id: str, team_id: int) -> None:
    push_dispatcher.notify_task_run_turn_completed(_task_run(task_run_id, team_id))


def tasks_cache() -> BaseCache:
    return get_tasks_cache()


def create_task_run_oauth_access_token(
    *, team_id: int, task_run_id: UUID, user_id: int, scopes: PosthogMcpScopes = "signals_scout"
) -> str:
    from products.tasks.backend.temporal.oauth import (  # noqa: PLC0415 -- keeps the Temporal registry off fixture imports
        create_oauth_access_token,
    )

    run = _task_run(str(task_run_id), team_id)
    return create_oauth_access_token(run.task, user=User.objects.get(id=user_id), run_id=run.id, scopes=scopes)


async def run_task_tool(*, team: Team, user: User, task_id: str) -> None:
    from products.tasks.backend.max_tools import (
        RunTaskTool,  # noqa: PLC0415 -- load tool dependencies only for tool tests
    )

    await RunTaskTool(team=team, user=user, config={})._arun_impl(task_id=task_id)
