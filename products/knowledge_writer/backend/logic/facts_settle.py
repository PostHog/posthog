"""Settlement of staged derived-knowledge facts changes via reviewed pull requests."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from uuid import UUID

import structlog

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration

from ...facts_cli.schema import FactsWorkspace, SettleOutput
from ..settings import WriterSettings
from .facts_github import FactsPublishBranchFn
from .records import StagedFactsChangePointer

logger = structlog.get_logger(__name__)


@frozen
class SettleWorkspace:
    repo_dir: Path
    base_sha: str
    before_files: dict[str, bytes]


SettleWorkspaceFn = Callable[[GitHubIntegration, str, str, str], AbstractContextManager[SettleWorkspace]]


@frozen
class PendingDerivedRun:
    task_id: UUID
    pointer: StagedFactsChangePointer


def find_pending_derived_run(
    writer: WriterSettings, *, docs_repository: str, pull_request_number: int
) -> PendingDerivedRun | None:
    raise NotImplementedError


def mark_derived_run_settled(task_id: UUID, team_id: int) -> None:
    raise NotImplementedError


def settle_derived_pull_request_in_python(
    *, workspace: FactsWorkspace, product: str, run_id: str, pr_number: int, merged: bool, staged_path: Path
) -> SettleOutput:
    raise NotImplementedError


def _read_staged_artifact_bytes(pending: PendingDerivedRun, team_id: int) -> bytes:
    raise NotImplementedError


@contextmanager
def _default_settle_workspace(
    github: GitHubIntegration, facts_repository: str, facts_branch: str, product_slug: str
) -> Iterator[SettleWorkspace]:
    raise NotImplementedError


def _publish_settled_register_pr(
    publish_fn: FactsPublishBranchFn,
    facts_gh: GitHubIntegration,
    pointer: StagedFactsChangePointer,
    *,
    base_sha: str,
    docs_repository: str,
    pull_request_number: int,
    merged: bool,
    repo_dir: Path,
    before_files: dict[str, bytes],
) -> None:
    raise NotImplementedError


def settle_derived_register_if_staged(
    team_id: int,
    repository: str,
    pull_request_number: int,
    *,
    merged: bool,
    workspace_fn: SettleWorkspaceFn | None = None,
    publish_fn: FactsPublishBranchFn | None = None,
) -> SettleOutput | None:
    raise NotImplementedError
