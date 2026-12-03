"""Collect repository commit activity or query a prepared history workspace.

Import this facade directly so the sandbox runtime stays off the general Tasks API import path.
"""

from collections.abc import Sequence
from contextlib import AbstractContextManager
from typing import Protocol

from products.tasks.backend.logic.services.repo_commit_activity import (
    RepositoryCommitActivity,
    RepositoryCommitActivityError,
    collect_repository_commit_activity,
)
from products.tasks.backend.logic.services.repository_history import open_repository_history as _open_repository_history


class RepositoryHistoryWorkspace(Protocol):
    @property
    def repositories(self) -> tuple[str, ...]: ...

    def shortlog(self, repository: str, *, timeout_seconds: int = 20) -> str: ...

    def log(
        self, repository: str, path: str | None = None, *, author: str | None = None, timeout_seconds: int = 20
    ) -> str: ...

    def show_commit(self, repository: str, sha: str, *, timeout_seconds: int = 20) -> str: ...


def open_repository_history(
    *, team_id: int, integration_id: int, repositories: Sequence[str]
) -> AbstractContextManager[RepositoryHistoryWorkspace]:
    return _open_repository_history(team_id=team_id, integration_id=integration_id, repositories=repositories)


__all__ = [
    "RepositoryCommitActivity",
    "RepositoryCommitActivityError",
    "RepositoryHistoryWorkspace",
    "open_repository_history",
    "collect_repository_commit_activity",
]
