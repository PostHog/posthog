"""Shared GitHub integration, pull request creation, review request, and draft formatting helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from django.conf import settings

import requests
import structlog

from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationManager
from posthog.models.integration import GitHubIntegration, GitHubIntegrationError

from products.tasks.backend.facade import api as tasks_facade

from ...facts_cli.schema import SettleSkip, StagedException
from ..facade.contracts import DocsRequest
from ..facade.enums import DocsRequestSource
from ..feature_flags import open_pull_requests_author_flag_state
from ..settings import WriterSettings, docs_source_for
from . import facts_limits
from .docs_pages import (
    DOCS_SOURCE_EXTENSIONS,
    CompanionCheck,
    PatchMismatch,
    ancestor_directories,
    changed_file_entry,
    changed_file_status,
    companion_check,
    decoded_text,
    is_companion_path,
    is_editable_base_mode,
)
from .grounding import MAX_GROUNDED_LINES, GroundingResult
from .records import (
    DOCS_CONTENT_ROOT_STATE_KEY,
    DRAFT_CONTENT_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    ROUTED_PAGE_KEYS_STATE_KEY,
    DraftContent,
    SourceChange,
    WriterPullRequest,
    draft_content_json,
    source_urls_of,
)
from .routing import SOURCE_REPOSITORY
from .server_commit import COMMIT_TIMEOUT_SECONDS, DIRECTORY_MODE, BaseEntry, BaseTree
from .writer_change import WriterChange, WriterChangeRefused, docs_folders_of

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


_COMPANION_BLOCK_RE = re.compile(
    rf"{re.escape(COMPANION_PR_START)}.*?{re.escape(COMPANION_PR_END)}",
    re.DOTALL,
)


DRAFT_FILE_PATCH_CHARACTERS = 4_000


DRAFT_PATCH_BUDGET_CHARACTERS = 60_000


MAX_DRAFTED_FILES = 200


MAX_DRAFTED_ENFORCERS = 50


OPEN_PULL_REQUESTS_OFF = "open_pull_requests_off"


AUTHOR_NOT_OPTED_IN = "author_not_opted_in"


AUTHOR_FLAG_UNREADABLE = "author_flag_unreadable"


NO_HUMAN_AUTHOR = "no_human_author"


REVIEW_REQUEST_FAILED = "review_request_failed"


REVIEW_REQUEST_REJECTED = "review_request_rejected"


DraftOutcome = Literal["refused", "logged", "opened", "joined", "failed", "left"]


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
            and not self.grounding.unsupported_lines
            and not self.extra_pages
            and not self.companion_flags
            and not self.rules_flags
            and not self.unrun_enforcers
        )


@dataclass(frozen=True)
class DraftAttempt:
    requests: tuple[DocsRequest, ...]
    task_id: UUID
    task_run_id: UUID
    team_id: int
    changed_files: list[dict] = field(default_factory=list)
    flags: DraftFlags | None = None
    stored_content: DraftContent | None = None


def link_back_block(source_urls: list[str]) -> str:
    lines = [f"- {source_url}" for source_url in source_urls]
    return "\n".join([LINK_BACK_START, *lines, LINK_BACK_END])


def companion_block(label: str, url: str) -> str:
    return f"{COMPANION_PR_START}\n- {label}: {url}\n{COMPANION_PR_END}"


def merge_companion_block(existing_body: str, label: str, url: str) -> str:
    companion = companion_block(label, url)
    cleaned = existing_body.rstrip()
    if not cleaned:
        return companion
    if _COMPANION_BLOCK_RE.search(cleaned):
        return _COMPANION_BLOCK_RE.sub(lambda _m: companion, cleaned, count=1)
    return f"{cleaned}\n\n{companion}"


def listed_line(line: str) -> str:
    if len(line) <= MAX_LISTED_LINE_CHARACTERS:
        return line
    return f"{line[:MAX_LISTED_LINE_CHARACTERS]}..."


def fenced_block(lines: tuple[str, ...]) -> str:
    longest_backtick_run = max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest_backtick_run + 1)
    return "\n".join([f"{fence}text", *lines, fence])


def listed_companion_flags(flags: DraftFlags) -> tuple[str, ...]:
    return (*flags.rules_flags, *flags.companion_flags[:MAX_LISTED_COMPANION_FLAGS])


def exceptions_sections(exceptions: Sequence[StagedException]) -> list[str]:
    if not exceptions:
        return []
    limit = facts_limits.MAX_PR_LISTED_EXCEPTIONS
    shown = exceptions[:limit]
    bullets = [
        f"- `{exc.rule if exc.rule.startswith('should:') else f'should:{exc.rule}'}` on `{exc.target}`: {listed_line(exc.why)}"
        for exc in shown
    ]
    sections = ["Granted policy exceptions:", "\n".join(bullets)]
    unlisted = len(exceptions) - len(shown)
    if unlisted:
        sections.append(f"{unlisted} more granted exceptions are not listed.")
    return sections


def skipped_operations_sections(skipped: Sequence[SettleSkip]) -> list[str]:
    if not skipped:
        return []
    limit = facts_limits.MAX_PR_LISTED_EXCEPTIONS
    shown = skipped[:limit]
    bullets = [f"- `{item.rule}` on `{item.target}`" for item in shown]
    sections = ["Skipped settlement operations:", "\n".join(bullets)]
    unlisted = len(skipped) - len(shown)
    if unlisted:
        sections.append(f"{unlisted} more skipped operations are not listed.")
    return sections


def flag_details(flags: DraftFlags) -> list[str]:
    sections: list[str] = []
    if not flags.grounding.ran:
        sections.append("Grounding did not run, so no added line was checked against the source change.")
    unsupported_lines = flags.grounding.unsupported_lines
    if unsupported_lines:
        listed_lines = tuple(listed_line(line) for line in unsupported_lines[:MAX_LISTED_UNSUPPORTED_LINES])
        unlisted_count = len(unsupported_lines) - len(listed_lines)
        sections.append("These added lines have no supporting quote in the source change:")
        sections.append(fenced_block(listed_lines))
        if unlisted_count:
            sections.append(f"{unlisted_count} more unsupported lines are not listed.")
    if flags.extra_pages:
        sections.append("These existing pages changed but were not routed to this request:")
        sections.append("\n".join(f"- {page_path}" for page_path in flags.extra_pages))
    if flags.rules_flags or flags.companion_flags:
        listed_flags = tuple(listed_line(flag) for flag in listed_companion_flags(flags))
        unlisted_count = len(flags.rules_flags) + len(flags.companion_flags) - len(listed_flags)
        sections.append("Check these edits outside the docs pages:")
        sections.append(fenced_block(listed_flags))
        if unlisted_count:
            sections.append(f"{unlisted_count} more edits outside the docs pages are not listed.")
    if flags.unrun_enforcers:
        sections.append(
            "The repository's own checks could not run in the writer's sandbox. "
            "Run them on the changed files before you merge:"
        )
        sections.append(fenced_block(tuple(listed_line(enforcer) for enforcer in flags.unrun_enforcers)))
    return sections


def flag_sections(flags: DraftFlags) -> list[str]:
    if flags.is_ready_for_review:
        return []
    return ["This is a draft. Check what is listed below before you mark it ready for review.", *flag_details(flags)]


def has_docs_feedback(requests: Sequence[DocsRequest]) -> bool:
    return any(request.source == DocsRequestSource.DOCS_FEEDBACK for request in requests)


def introduction(requests: Sequence[DocsRequest]) -> list[str]:
    requesters = dict.fromkeys(request.requested_by for request in requests if request.requested_by)
    requester = f" for {', '.join(requesters)}" if requesters else ""
    is_from_reader_feedback = has_docs_feedback(requests)
    hero = [] if is_from_reader_feedback else [f'<img src="{HERO_IMAGE_URL}" alt="Your code shipped" width="600">']
    origin = (
        "Readers reported a problem with the docs page linked below. Knowledge Writer checked the report"
        if is_from_reader_feedback
        else "Knowledge Writer read the merged code linked below"
    )
    return [
        *hero,
        "## 🦔 Don't forget about me!",
        f"{origin} and drafted this docs update{requester}. Your mission, should you choose to accept it:",
        "1. Check that the docs match what the code does.\n2. Fix anything it got wrong.\n3. Approve and merge.",
        "Knowledge Writer never merges its own pull requests, so nothing ships until someone merges this one, "
        f"and it closes itself after {STALE_AFTER.days} days without an approval.",
        "*Docs don't ship themselves. Well... actually.* ✨",
    ]


def pull_request_body(requests: Sequence[DocsRequest], flags: DraftFlags, *, extra_sections: Sequence[str] = ()) -> str:
    return "\n\n".join(
        [*introduction(requests), *flag_sections(flags), *extra_sections, link_back_block(source_urls_of(requests))]
    )


def docs_github(team_id: int, docs_owner: str, *, priority: Priority) -> GitHubIntegration | None:
    for integration in IntegrationManager.github.oauth.list(team_id):
        if str(integration.config.get("account", {}).get("name", "")).lower() == docs_owner.lower():
            return GitHubIntegration(integration, source="knowledge_writer", priority=priority)
    return None


def source_repository_github(team_id: int) -> GitHubIntegration | None:
    return docs_github(team_id, SOURCE_REPOSITORY.split("/", 1)[0], priority=Priority.NORMAL)


def source_github(team_id: int, source: SourceChange, docs_repository: str) -> GitHubIntegration | None:
    if source.repository is None:
        return None
    return docs_github(team_id, source.repository.split("/", 1)[0], priority=Priority.NORMAL) or docs_github(
        team_id, docs_repository.split("/", 1)[0], priority=Priority.NORMAL
    )


def github_app_login() -> str | None:
    slug = settings.GITHUB_APP_SLUG
    return f"{slug}[bot]".lower() if slug else None


def is_transient_status(status_code: int) -> bool:
    return status_code >= 500 or status_code == 429


def github_step_failed(step: str, response: dict) -> GitHubStepFailed:
    status_code = response.get("status_code")
    return GitHubStepFailed(step=step, status_code=status_code if isinstance(status_code, int) else None)


def already_open_pull_request(
    github: GitHubIntegration, repository: str, head_branch: str, created: dict
) -> WriterPullRequest | None:
    if created.get("status_code") != 422:
        return None
    listed = github.get_open_pull_request_for_head(repository, head_branch)
    if listed is None or not isinstance(listed.get("url"), str):
        return None
    return WriterPullRequest(number=int(listed["number"]), url=str(listed["url"]), head_branch=head_branch)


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
    kwargs: dict[str, object] = {
        "title": title[:255],
        "body": body,
        "head_branch": head_branch,
        "draft": draft,
    }
    if base_branch is not None:
        kwargs["base_branch"] = base_branch
    created = github.create_pull_request(repository.split("/", 1)[1], **kwargs)  # type: ignore[arg-type]
    if created.get("success"):
        return WriterPullRequest(
            number=int(created["pr_number"]),
            url=str(created["pr_url"]),
            head_branch=head_branch,
        )
    already_open = already_open_pull_request(github, repository, head_branch, created)
    if already_open is not None:
        logger.info("knowledge_writer_pull_request_adopted", pull_request_number=already_open.number)
        return already_open
    return github_step_failed("create_pull_request", created)


def patch_companion_link_on_pr(
    github: GitHubIntegration,
    repository: str,
    pull_request: WriterPullRequest,
    *,
    label: str,
    companion_url: str,
) -> None:
    get_resp = github.api_request(
        "GET",
        f"/repos/{repository}/pulls/{pull_request.number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    existing_body = ""
    if get_resp.status_code == 200 and isinstance(get_resp.json(), dict):
        existing_body = str(get_resp.json().get("body") or "")
    updated_body = merge_companion_block(existing_body, label, companion_url)
    if updated_body == existing_body.rstrip():
        return
    github.api_request(
        "PATCH",
        f"/repos/{repository}/pulls/{pull_request.number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
        json_body={"body": updated_body},
        timeout=COMMIT_TIMEOUT_SECONDS,
    )


def author_opt_in_state(author_login: str | None) -> bool | None:
    if author_login is None or author_login.lower() == github_app_login():
        return False
    return open_pull_requests_author_flag_state(author_login)


def is_review_requested_from(
    github: GitHubIntegration, repository: str, pull_request_number: int, author_login: str
) -> bool:
    try:
        listed = github.get_pull_request(repository, pull_request_number)
    except GITHUB_READ_ERRORS:
        return False
    requested_logins = {str(login).lower() for login in listed.get("requested_reviewers") or []}
    return bool(listed.get("success")) and author_login.lower() in requested_logins


def request_author_review(
    github: GitHubIntegration, repository: str, pull_request_number: int, author_login: str | None
) -> AuthorReview:
    if author_login is None or author_login.lower() == github_app_login():
        return AuthorReview(requested_login=None, skip_reason=NO_HUMAN_AUTHOR)
    try:
        requested = github.request_pull_request_reviews(repository, pull_request_number, [author_login])
    except Exception:
        logger.warning("knowledge_writer_review_request_raised", pull_request_number=pull_request_number, exc_info=True)
        requested = {"success": False}
    if not requested.get("success") and is_review_requested_from(github, repository, pull_request_number, author_login):
        return AuthorReview(requested_login=author_login)
    if not requested.get("success"):
        status_code = requested.get("status_code")
        return AuthorReview(
            requested_login=None,
            skip_reason=REVIEW_REQUEST_FAILED,
            status_code=status_code if isinstance(status_code, int) else None,
        )
    requested_logins = {str(login).lower() for login in requested.get("requested_reviewers") or []}
    if author_login.lower() not in requested_logins:
        return AuthorReview(requested_login=None, skip_reason=REVIEW_REQUEST_REJECTED)
    return AuthorReview(requested_login=author_login)


def is_transient_review_failure(review: AuthorReview) -> bool:
    if review.skip_reason != REVIEW_REQUEST_FAILED:
        return False
    return review.status_code is None or is_transient_status(review.status_code)


def is_absent_or_directory(entry: BaseEntry | None) -> bool:
    return entry is None or entry.mode == DIRECTORY_MODE


def head_texts(change: WriterChange) -> dict[str, str | None]:
    return {path: decoded_text(content) for path, content in change.written.items()}


def changed_files_for(change: WriterChange, tree: BaseTree) -> list[dict] | None:
    ancestors = {directory for path in change.paths for directory in ancestor_directories(path) if directory}
    if any(not is_absent_or_directory(tree.entries.get(directory)) for directory in ancestors):
        return None
    head_by_path = head_texts(change)
    changed_files: list[dict] = []
    for path in sorted(change.paths):
        base_entry = tree.entries.get(path)
        if not is_editable_base_mode(None if base_entry is None else base_entry.mode):
            return None
        if base_entry is None and path in change.deleted:
            return None
        base_text = tree.texts.get(path) if base_entry is not None else ""
        if base_text is None and is_page_source_or_companion(path):
            return None
        head_text = head_by_path.get(path) if path in change.written else ""
        status = changed_file_status(is_in_base=base_entry is not None, is_deleted=path in change.deleted)
        try:
            changed_files.append(changed_file_entry(path, status, base_text, head_text, change.patches.get(path)))
        except PatchMismatch as mismatch:
            raise WriterChangeRefused("patch_mismatch") from mismatch
    return changed_files


def is_page_source_or_companion(path: str) -> bool:
    return path.endswith(DOCS_SOURCE_EXTENSIONS) or is_companion_path(path)


def publication_check(
    changed_files: list[dict],
    docs_folders: tuple[str, ...],
    docs_repository: str,
    base_texts: Mapping[str, str | None],
    head_texts_map: Mapping[str, str | None],
) -> CompanionCheck:
    docs_url_path = urlparse(docs_source_for(docs_repository).docs_url_prefix).path
    companion = companion_check(changed_files, docs_folders, docs_url_path, base_texts, head_texts_map)
    if companion.refusal is not None:
        return companion
    if not all(is_page_source_or_companion(changed_file["filename"]) for changed_file in changed_files):
        return CompanionCheck(refusal="non_page_file", flags=())
    if any(head_text is None for head_text in head_texts_map.values()):
        return CompanionCheck(refusal="non_text_file", flags=())
    return companion


def docs_folders_for(writer: WriterSettings, task_id: UUID, team_id: int) -> tuple[str, ...]:
    return docs_folders_of(writer, tasks_facade.read_task_state_entry(task_id, team_id, DOCS_CONTENT_ROOT_STATE_KEY))


def routed_page_keys(task_id: UUID, team_id: int) -> frozenset[str]:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, ROUTED_PAGE_KEYS_STATE_KEY)
    if not isinstance(stored, list):
        return frozenset()
    return frozenset(page_key for page_key in stored if isinstance(page_key, str))


def drafted_files(changed_files: list[dict]) -> list[dict]:
    drafted: list[dict] = []
    remaining_patch_characters = DRAFT_PATCH_BUDGET_CHARACTERS
    for changed_file in changed_files:
        patch = changed_file.get("patch")
        kept_patch = (
            patch[: min(DRAFT_FILE_PATCH_CHARACTERS, remaining_patch_characters)] if isinstance(patch, str) else ""
        )
        remaining_patch_characters -= len(kept_patch)
        drafted.append(
            {
                "filename": changed_file.get("filename"),
                "status": changed_file.get("status"),
                "patch": kept_patch,
                "is_patch_truncated": isinstance(patch, str) and len(kept_patch) < len(patch),
            }
        )
    return drafted


def draft_content(draft: DraftAttempt) -> DraftContent:
    if draft.stored_content is not None:
        return draft.stored_content
    flags = draft.flags
    return DraftContent(
        task_run_id=str(draft.task_run_id),
        files=drafted_files(draft.changed_files[:MAX_DRAFTED_FILES]),
        changed_file_count=len(draft.changed_files),
        are_files_truncated=len(draft.changed_files) > MAX_DRAFTED_FILES,
        extra_pages=list(flags.extra_pages) if flags is not None else None,
        unsupported_lines=[listed_line(line) for line in flags.grounding.unsupported_lines[:MAX_GROUNDED_LINES]]
        if flags is not None
        else None,
        grounding_ran=flags.grounding.ran if flags is not None else None,
        companion_flags=[listed_line(flag) for flag in listed_companion_flags(flags)] if flags is not None else None,
        unrun_enforcers=[listed_line(enforcer) for enforcer in flags.unrun_enforcers[:MAX_DRAFTED_ENFORCERS]]
        if flags is not None
        else None,
    )


def store_draft_content(draft: DraftAttempt) -> None:
    stored = draft_content_json.dump_python(draft_content(draft), mode="json")
    tasks_facade.update_task_state_entry(
        draft.task_id, draft.team_id, DRAFT_CONTENT_STATE_KEY, lambda _c: (stored, None)
    )


def record_pull_request_failure(task_id: UUID, team_id: int, reason: str) -> None:
    logger.warning("knowledge_writer_pull_request_failed", task_id=str(task_id), team_id=team_id, reason=reason)
    tasks_facade.update_task_state_entry(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, lambda _c: (reason, None))


def refuse_publication(task_id: UUID, team_id: int, task_run_id: UUID, reason: str) -> None:
    capture_exception(
        WriterPullRequestFailed("knowledge writer refused to publish a docs branch"),
        {"team_id": team_id, "task_run_id": str(task_run_id), "reason": reason},
    )
    record_pull_request_failure(task_id, team_id, reason)


def reported_step_failure(step_failed: GitHubStepFailed, team_id: int, task_run_id: UUID) -> WriterPullRequestFailed:
    logger.warning(
        "knowledge_writer_pull_request_step_failed",
        task_run_id=str(task_run_id),
        team_id=team_id,
        step=step_failed.step,
        status_code=step_failed.status_code,
    )
    failure = WriterPullRequestFailed(
        f"knowledge writer docs pull request failed: {step_failed.step} {step_failed.status_code}"
    )
    capture_exception(
        failure,
        {
            "team_id": team_id,
            "task_run_id": str(task_run_id),
            "step": step_failed.step,
            "status_code": step_failed.status_code,
        },
    )
    return failure


STALE_AFTER = timedelta(days=7)


HERO_IMAGE_URL = "https://raw.githubusercontent.com/PostHog/pr-assets/00b66e36022a4466c051b5736984156d9d765998/2026/12/97642af0-0125-4c19-b749-2be3298ff0c4.png"
