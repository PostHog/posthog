"""Two-repository (facts + docs) draft validation, telemetry, and PR publication."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol
from uuid import UUID

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration

from products.tasks.backend.facade.contracts import TaskRunDTO

from ..settings import WriterSettings
from .facts_guard import FactsChangeManifest
from .github_prs import AuthorReview, DraftAttempt, DraftFlags, DraftOutcome
from .records import DocsRequest, SourceChange, WriterPullRequest
from .server_commit import BaseTree
from .writer_change import WriterChange


class CaptureDraftFn(Protocol):
    def __call__(
        self,
        draft: DraftAttempt,
        *,
        outcome: DraftOutcome,
        refusal: str | None = None,
        failure: str | None = None,
        pull_request_url: str | None = None,
        review: AuthorReview | None = None,
    ) -> None: ...


@frozen
class TwoRepoPublishResult:
    stage: str
    facts_pull_request: WriterPullRequest | None = None
    docs_pull_request: WriterPullRequest | None = None
    refusal: str | None = None


@frozen
class _LoadedArtifacts:
    facts_manifest: FactsChangeManifest
    facts_storage_path: str
    writer_change: WriterChange | None


@frozen
class _PublishBranches:
    product_slug: str
    facts_base_sha: str
    facts_base_branch: str
    facts_head_branch: str
    docs_base_sha: str | None
    docs_head_branch: str | None


def _noop_capture_draft(
    draft: DraftAttempt,
    *,
    outcome: DraftOutcome,
    refusal: str | None = None,
    failure: str | None = None,
    pull_request_url: str | None = None,
    review: AuthorReview | None = None,
) -> None:
    raise NotImplementedError


def _set_task_state(task_id: UUID, team_id: int, key: str, value: object) -> None:
    raise NotImplementedError


def _refuse_two_repo(draft: DraftAttempt, reason: str, capture_draft_fn: CaptureDraftFn) -> TwoRepoPublishResult:
    raise NotImplementedError


def _fail_two_repo(draft: DraftAttempt, reason: str, capture_draft_fn: CaptureDraftFn) -> TwoRepoPublishResult:
    raise NotImplementedError


def _read_publish_branches(task_id: UUID, team_id: int, writer: WriterSettings) -> _PublishBranches | None:
    raise NotImplementedError


def _read_manifest_artifacts(run: TaskRunDTO, team_id: int) -> _LoadedArtifacts | None:
    raise NotImplementedError


def _prefix_from_facts_tree(tree_texts: Mapping[str, str | None], product_slug: str) -> str:
    raise NotImplementedError


def _load_facts_guard_tree(
    facts_github: GitHubIntegration,
    facts_repository: str,
    facts_base_sha: str,
    product_slug: str,
    manifest_paths: frozenset[str],
) -> BaseTree:
    raise NotImplementedError


def _check_docs_change(
    writer_change: WriterChange,
    *,
    docs_gh: GitHubIntegration,
    writer: WriterSettings,
    branches: _PublishBranches,
    source_change: SourceChange,
    task_id: UUID,
    team_id: int,
) -> tuple[list[dict], DraftFlags]:
    raise NotImplementedError


def _enforce_rollout_gates(
    draft: DraftAttempt,
    *,
    team_id: int,
    author_login: str | None,
    is_final_attempt: bool,
    capture_draft_fn: CaptureDraftFn,
) -> TwoRepoPublishResult | None:
    raise NotImplementedError


def _ensure_facts_pull_request(
    facts_github: GitHubIntegration,
    facts_repository: str,
    *,
    request: DocsRequest,
    branches: _PublishBranches,
    facts_manifest: FactsChangeManifest,
    draft: DraftAttempt,
    open_as_draft: bool,
    capture_draft_fn: CaptureDraftFn,
) -> WriterPullRequest | TwoRepoPublishResult:
    raise NotImplementedError


def _store_staged_pointer_if_needed(
    run: TaskRunDTO,
    team_id: int,
    *,
    loaded: _LoadedArtifacts,
    branches: _PublishBranches,
    docs_repository: str,
    docs_pr: WriterPullRequest,
    facts_repository: str,
    facts_pr: WriterPullRequest,
) -> None:
    raise NotImplementedError


def _publish_companion_docs_pr(
    run: TaskRunDTO,
    team_id: int,
    *,
    docs_gh: GitHubIntegration,
    facts_github: GitHubIntegration,
    writer: WriterSettings,
    facts_repository: str,
    request: DocsRequest,
    source_change: SourceChange,
    branches: _PublishBranches,
    loaded: _LoadedArtifacts,
    docs_flags: DraftFlags,
    facts_pr: WriterPullRequest,
    draft: DraftAttempt,
    is_final_attempt: bool,
    capture_draft_fn: CaptureDraftFn,
) -> TwoRepoPublishResult:
    raise NotImplementedError


def _validate_two_repo_changes(
    *,
    facts_github: GitHubIntegration,
    docs_gh: GitHubIntegration,
    facts_repository: str,
    writer: WriterSettings,
    branches: _PublishBranches,
    loaded: _LoadedArtifacts,
    source_change: SourceChange,
    draft: DraftAttempt,
) -> tuple[DraftAttempt, DraftFlags | None]:
    raise NotImplementedError


def publish_two_repo_change(
    run: TaskRunDTO,
    *,
    team_id: int,
    writer: WriterSettings,
    facts_repository: str,
    is_final_attempt: bool = True,
    capture_draft_fn: CaptureDraftFn = _noop_capture_draft,
) -> TwoRepoPublishResult:
    raise NotImplementedError
