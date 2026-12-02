"""Shared GitHub integration, pull request creation, review request, and draft formatting helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

import requests
import structlog

from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.models.integration import GitHubIntegration, GitHubIntegrationError

from ..facade.contracts import DocsRequest
from ..settings import WriterSettings
from .docs_pages import CompanionCheck
from .grounding import GroundingResult
from .records import DraftContent, SourceChange, WriterPullRequest
from .server_commit import BaseEntry, BaseTree
from .writer_change import WriterChange

logger = structlog.get_logger(__name__)
GITHUB_READ_ERRORS = (
    requests.RequestException,
    GitHubIntegrationError,
    GitHubRateLimitError,
    GitHubEgressBudgetExhausted,
)
LINK_BACK_START = "<!-- knowledge-writer-sources -->"
LINK_BACK_END = "<!-- /knowledge-writer-sources -->"
COMPANION_PR_START = "<!-- knowledge-writer-companion -->"
COMPANION_PR_END = "<!-- /knowledge-writer-companion -->"
_COMPANION_BLOCK_RE = re.compile(f"{re.escape(COMPANION_PR_START)}.*?{re.escape(COMPANION_PR_END)}", re.DOTALL)
DRAFT_FILE_PATCH_CHARACTERS = 4000
DRAFT_PATCH_BUDGET_CHARACTERS = 60000
MAX_DRAFTED_FILES = 200
MAX_DRAFTED_ENFORCERS = 50
OPEN_PULL_REQUESTS_OFF = "open_pull_requests_off"
AUTHOR_NOT_OPTED_IN = "author_not_opted_in"
AUTHOR_FLAG_UNREADABLE = "author_flag_unreadable"
NO_HUMAN_AUTHOR = "no_human_author"
REVIEW_REQUEST_FAILED = "review_request_failed"
REVIEW_REQUEST_REJECTED = "review_request_rejected"
DraftOutcome = Literal["refused", "logged", "opened", "failed"]
MAX_LISTED_UNSUPPORTED_LINES = 50
MAX_LISTED_LINE_CHARACTERS = 300
MAX_LISTED_COMPANION_FLAGS = 50


class OpenPullRequestsUnavailable(Exception):
    pass


class WriterPullRequestFailed(Exception):
    pass


@dataclass(frozen=True)
class GitHubStepFailed:
    step: str
    status_code: int | None


@dataclass(frozen=True)
class AuthorReview:
    requested_login: str | None
    skip_reason: str | None = None
    status_code: int | None = None


@dataclass(frozen=True)
class DraftFlags:
    grounding: GroundingResult
    extra_pages: tuple[str, ...]
    companion_flags: tuple[str, ...]
    rules_flags: tuple[str, ...] = ()
    unrun_enforcers: tuple[str, ...] = ()

    @property
    def is_ready_for_review(self) -> bool:
        return (
            self.grounding.ran
            and (not self.grounding.unsupported_lines)
            and (not self.extra_pages)
            and (not self.companion_flags)
            and (not self.rules_flags)
            and (not self.unrun_enforcers)
        )


@dataclass(frozen=True)
class DraftAttempt:
    request: DocsRequest
    task_id: UUID
    task_run_id: UUID
    team_id: int
    changed_files: list[dict] = field(default_factory=list)
    flags: DraftFlags | None = None
    stored_content: DraftContent | None = None


def link_back_block(source_urls: list[str]) -> str:
    raise NotImplementedError


def companion_block(label: str, url: str) -> str:
    raise NotImplementedError


def merge_companion_block(existing_body: str, label: str, url: str) -> str:
    raise NotImplementedError


def listed_line(line: str) -> str:
    raise NotImplementedError


def fenced_block(lines: tuple[str, ...]) -> str:
    raise NotImplementedError


def listed_companion_flags(flags: DraftFlags) -> tuple[str, ...]:
    raise NotImplementedError


def _unsupported_lines_sections(unsupported_lines: tuple[str, ...]) -> list[str]:
    raise NotImplementedError


def _companion_flags_sections(flags: DraftFlags) -> list[str]:
    raise NotImplementedError


def flag_sections(flags: DraftFlags) -> list[str]:
    raise NotImplementedError


def pull_request_body(request: DocsRequest, flags: DraftFlags) -> str:
    raise NotImplementedError


def docs_github(team_id: int, docs_owner: str, *, priority: Priority) -> GitHubIntegration | None:
    raise NotImplementedError


def source_repository_github(team_id: int) -> GitHubIntegration | None:
    raise NotImplementedError


def source_github(team_id: int, source: SourceChange, docs_repository: str) -> GitHubIntegration | None:
    raise NotImplementedError


def github_app_login() -> str | None:
    raise NotImplementedError


def is_transient_status(status_code: int) -> bool:
    raise NotImplementedError


def github_step_failed(step: str, response: dict) -> GitHubStepFailed:
    raise NotImplementedError


def already_open_pull_request(
    github: GitHubIntegration, repository: str, head_branch: str, created: dict
) -> WriterPullRequest | None:
    raise NotImplementedError


def open_or_adopt_repo_pr(
    github: GitHubIntegration,
    repository: str,
    *,
    title: str,
    body: str,
    head_branch: str,
    base_branch: str | None = None,
    draft: bool,
) -> WriterPullRequest | GitHubStepFailed:
    raise NotImplementedError


def patch_companion_link_on_pr(
    github: GitHubIntegration, repository: str, pull_request: WriterPullRequest, *, label: str, companion_url: str
) -> None:
    raise NotImplementedError


def author_opt_in_state(author_login: str | None) -> bool | None:
    raise NotImplementedError


def is_review_requested_from(
    github: GitHubIntegration, repository: str, pull_request_number: int, author_login: str
) -> bool:
    raise NotImplementedError


def request_author_review(
    github: GitHubIntegration, repository: str, pull_request_number: int, author_login: str | None
) -> AuthorReview:
    raise NotImplementedError


def is_transient_review_failure(review: AuthorReview) -> bool:
    raise NotImplementedError


def is_absent_or_directory(entry: BaseEntry | None) -> bool:
    raise NotImplementedError


def head_texts(change: WriterChange) -> dict[str, str | None]:
    raise NotImplementedError


def changed_files_for(change: WriterChange, tree: BaseTree) -> list[dict] | None:
    raise NotImplementedError


def is_page_source_or_companion(path: str) -> bool:
    raise NotImplementedError


def publication_check(
    changed_files: list[dict],
    docs_folders: tuple[str, ...],
    docs_repository: str,
    base_texts: Mapping[str, str | None],
    head_texts_map: Mapping[str, str | None],
) -> CompanionCheck:
    raise NotImplementedError


def docs_folders_for(writer: WriterSettings, task_id: UUID, team_id: int) -> tuple[str, ...]:
    raise NotImplementedError


def routed_page_keys(task_id: UUID, team_id: int) -> frozenset[str]:
    raise NotImplementedError


def drafted_files(changed_files: list[dict]) -> list[dict]:
    raise NotImplementedError


def draft_content(draft: DraftAttempt) -> DraftContent:
    raise NotImplementedError


def store_draft_content(draft: DraftAttempt) -> None:
    raise NotImplementedError


def record_pull_request_failure(task_id: UUID, team_id: int, reason: str) -> None:
    raise NotImplementedError


def refuse_publication(task_id: UUID, team_id: int, task_run_id: UUID, reason: str) -> None:
    raise NotImplementedError


def reported_step_failure(step_failed: GitHubStepFailed, team_id: int, task_run_id: UUID) -> WriterPullRequestFailed:
    raise NotImplementedError
