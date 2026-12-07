"""Docs and companion pull request publication, draft telemetry, and settlement orchestration."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from urllib.parse import quote
from uuid import UUID

import structlog
from pydantic import ValidationError

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team
from posthog.ph_client import ph_scoped_capture

from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

from ...facts_cli.schema import FactsError
from .. import settings as kw_settings
from ..facade.contracts import DocsRequest
from ..feature_flags import facts_writes_flag_state, open_pull_requests_flag_state
from ..settings import WriterSettings
from .docs_pages import CompanionCheck, decoded_text, extra_pages
from .facts_github import delete_stale_facts_branch
from .facts_guard import FactsChangeRefused
from .facts_limits import MAX_FACTS_BLOB_BYTES
from .facts_publish import publish_two_repo_change
from .facts_settle import settle_derived_register_if_staged
from .github_prs import (
    AUTHOR_FLAG_UNREADABLE,
    AUTHOR_NOT_OPTED_IN,
    COMPANION_PR_END,
    COMPANION_PR_START,
    GITHUB_READ_ERRORS,
    LINK_BACK_END,
    LINK_BACK_START,
    NO_HUMAN_AUTHOR,
    OPEN_PULL_REQUESTS_OFF,
    REVIEW_REQUEST_FAILED,
    REVIEW_REQUEST_REJECTED,
    AuthorReview,
    DraftAttempt,
    DraftFlags,
    DraftOutcome,
    GitHubStepFailed,
    OpenPullRequestsUnavailable,
    WriterPullRequestFailed,
    already_open_pull_request,
    author_opt_in_state,
    changed_files_for,
    docs_folders_for,
    docs_github,
    draft_content,
    drafted_files,
    fenced_block,
    flag_sections,
    github_app_login,
    github_step_failed,
    head_texts,
    is_absent_or_directory,
    is_page_source_or_companion,
    is_review_requested_from,
    is_transient_review_failure,
    is_transient_status,
    link_back_block,
    listed_companion_flags,
    listed_line,
    open_or_adopt_repo_pr,
    publication_check,
    pull_request_body,
    record_pull_request_failure,
    refuse_publication,
    reported_step_failure,
    request_author_review,
    routed_page_keys,
    source_github,
    source_repository_github,
    store_draft_content,
)
from .grounding import ground_draft
from .launch import HEAD_BRANCH_PREFIX, replace_entry_with
from .product_scope import facts_repository_from_env
from .records import (
    BASE_SHA_STATE_KEY,
    DRAFT_CONTENT_STATE_KEY,
    FACTS_HEAD_BRANCH_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    PUBLISH_STAGE_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    DraftContent,
    SourceChange,
    WriterPullRequest,
    draft_content_json,
    pull_request_json,
    stored_request,
    stored_source_change,
)
from .server_commit import DocsCommitFailed, base_tree, build_commit, publish_ref
from .writer_change import WriterChange, WriterChangeRefused, parse_writer_change, writer_change_artifact

__all__ = [
    "AUTHOR_FLAG_UNREADABLE",
    "AUTHOR_NOT_OPTED_IN",
    "AuthorReview",
    "COMPANION_PR_END",
    "COMPANION_PR_START",
    "CloseReason",
    "CompanionCheck",
    "DRAFT_EVENT",
    "DraftAttempt",
    "DraftFlags",
    "DraftOutcome",
    "GITHUB_READ_ERRORS",
    "GitHubStepFailed",
    "LINK_BACK_END",
    "LINK_BACK_START",
    "NO_HUMAN_AUTHOR",
    "OPEN_PULL_REQUESTS_OFF",
    "OUTCOME_EVENT",
    "OpenPullRequestsUnavailable",
    "PublishedPullRequest",
    "REVIEW_REQUEST_FAILED",
    "REVIEW_REQUEST_REJECTED",
    "WriterPullRequestFailed",
    "already_open_pull_request",
    "author_opt_in_state",
    "capture_draft",
    "capture_writer_event",
    "changed_files_for",
    "decoded_text",
    "docs_folders_for",
    "docs_github",
    "draft_content",
    "drafted_files",
    "fail_draft",
    "fenced_block",
    "flag_sections",
    "github_app_login",
    "github_step_failed",
    "head_texts",
    "is_absent_or_directory",
    "is_page_source_or_companion",
    "is_review_requested_from",
    "is_transient_review_failure",
    "is_transient_status",
    "link_back_block",
    "listed_companion_flags",
    "listed_line",
    "open_or_adopt_repo_pr",
    "open_pull_request",
    "open_pull_request_for_run",
    "open_writer_pull_requests",
    "publication_check",
    "publish_change",
    "pull_request_body",
    "read_writer_change",
    "record_pull_request_failure",
    "refuse_draft",
    "refuse_publication",
    "reported_step_failure",
    "request_author_review",
    "routed_page_keys",
    "send_writer_event",
    "settle_derived_register_if_staged",
    "settle_publication",
    "settle_pull_request",
    "source_github",
    "source_repository_github",
    "store_draft_content",
]

logger = structlog.get_logger(__name__)

PULL_REQUESTS_PER_PAGE = 100
MAX_PULL_REQUEST_PAGES = 20
DRAFT_EVENT = "knowledge_writer draft"
OUTCOME_EVENT = "knowledge_writer outcome"
REVIEWS_PER_PAGE = 100
MAX_REVIEW_PAGES = 10
SECONDS_PER_HOUR = 3600
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CloseReason = Literal["merged", "closed_by_reviewer", "closed_stale"]


@dataclass(frozen=True)
class PublishedPullRequest:
    repository: str
    number: int
    companion_pull_requests: tuple[tuple[str, int], ...] = ()


def writer_pull_request(listed: dict, docs_repository: str, app_login: str | None) -> WriterPullRequest | None:
    body = listed.get("body") or ""
    head = listed.get("head") or {}
    head_repository = str((head.get("repo") or {}).get("full_name", "")).lower()
    author_login = str((listed.get("user") or {}).get("login", "")).lower()
    if app_login is None or author_login != app_login:
        return None
    if head_repository != docs_repository.lower() or LINK_BACK_START not in body:
        return None
    return WriterPullRequest(number=listed["number"], url=listed["html_url"], head_branch=head["ref"])


def _fetch_open_pull_requests_page(github: GitHubIntegration, docs_repository: str, page: int) -> list[dict] | None:
    try:
        response = github.api_request(
            "GET",
            f"/repos/{docs_repository}/pulls",
            endpoint="/repos/{owner}/{repo}/pulls",
            params={"state": "open", "per_page": PULL_REQUESTS_PER_PAGE, "page": page},
        )
    except GITHUB_READ_ERRORS as error:
        logger.warning("knowledge_writer_open_pull_requests_deferred", error_type=type(error).__name__)
        raise OpenPullRequestsUnavailable(type(error).__name__) from error
    if is_transient_status(response.status_code):
        logger.warning("knowledge_writer_open_pull_requests_deferred", status_code=response.status_code)
        raise OpenPullRequestsUnavailable(f"status {response.status_code}")
    if response.status_code != 200:
        logger.warning("knowledge_writer_open_pull_requests_failed", status_code=response.status_code)
        return None
    listed = response.json()
    return listed if isinstance(listed, list) else None


def open_writer_pull_requests(writer: WriterSettings) -> list[WriterPullRequest] | None:
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        return None
    app_login = github_app_login()
    found: list[WriterPullRequest] = []
    for page in range(1, MAX_PULL_REQUEST_PAGES + 1):
        listed_page = _fetch_open_pull_requests_page(github, writer.docs_repository, page)
        if listed_page is None:
            return None
        found.extend(
            pr for listed in listed_page if (pr := writer_pull_request(listed, writer.docs_repository, app_login))
        )
        if len(listed_page) < PULL_REQUESTS_PER_PAGE:
            return found
    logger.warning("knowledge_writer_open_pull_requests_truncated", pages=MAX_PULL_REQUEST_PAGES)
    return None


def _publish_derived_run(
    run: TaskRunDTO,
    *,
    team_id: int,
    writer: WriterSettings,
    facts_repo: str,
    is_final_attempt: bool,
) -> PublishedPullRequest | None:
    two_repo = publish_two_repo_change(
        run,
        team_id=team_id,
        writer=writer,
        facts_repository=facts_repo,
        is_final_attempt=is_final_attempt,
        capture_draft_fn=capture_draft,
    )
    if two_repo.stage == "published" and two_repo.docs_pull_request is not None:
        companions = (
            ((facts_repo, two_repo.facts_pull_request.number),) if two_repo.facts_pull_request is not None else ()
        )
        return PublishedPullRequest(
            repository=writer.docs_repository,
            number=two_repo.docs_pull_request.number,
            companion_pull_requests=companions,
        )
    if two_repo.stage == "published" and two_repo.facts_pull_request is not None:
        return PublishedPullRequest(repository=facts_repo, number=two_repo.facts_pull_request.number)
    return None


def open_pull_request_for_run(
    task_run_id: UUID, *, team_id: int, is_final_attempt: bool = True
) -> PublishedPullRequest | None:
    writer = kw_settings.writer_settings()
    if writer is None or writer.team_id != team_id:
        log_skipped_publication(task_run_id, team_id, "unconfigured")
        return None
    run = tasks_facade.get_task_run(task_run_id, team_id)
    if run is None or run.task_origin_product != tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER:
        log_skipped_publication(task_run_id, team_id, "not_a_writer_run")
        return None
    published = tasks_facade.read_task_state_entry(run.task_id, team_id, PULL_REQUEST_STATE_KEY)
    if isinstance(published, dict):
        return finish_published_pull_request(
            run, team_id, writer, pull_request_json.validate_python(published), is_final_attempt=is_final_attempt
        )
    product_slug = tasks_facade.read_task_state_entry(run.task_id, team_id, PRODUCT_SLUG_STATE_KEY)
    facts_repo = writer.facts_repository or facts_repository_from_env()
    if isinstance(product_slug, str) and product_slug and facts_repo:
        if _is_facts_publication_delivered(run, team_id) or _is_facts_writes_on(team_id):
            return _publish_derived_run(
                run,
                team_id=team_id,
                writer=writer,
                facts_repo=facts_repo,
                is_final_attempt=is_final_attempt,
            )
        _withdraw_facts_branch(run, team_id, facts_repo)
    return publish_change(run, team_id, writer, is_final_attempt=is_final_attempt)


def _is_facts_publication_delivered(run: TaskRunDTO, team_id: int) -> bool:
    return tasks_facade.read_task_state_entry(run.task_id, team_id, PUBLISH_STAGE_STATE_KEY) == "published"


def _is_facts_writes_on(team_id: int) -> bool:
    is_facts_writes_on = facts_writes_flag_state(Team.objects.get(id=team_id))
    if is_facts_writes_on is None:
        raise WriterPullRequestFailed("knowledge writer could not read the facts writes flag")
    return is_facts_writes_on


def _withdraw_facts_branch(run: TaskRunDTO, team_id: int, facts_repository: str) -> None:
    facts_head_branch = tasks_facade.read_task_state_entry(run.task_id, team_id, FACTS_HEAD_BRANCH_STATE_KEY)
    if not isinstance(facts_head_branch, str):
        return
    facts_gh = docs_github(team_id, facts_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if facts_gh is None:
        raise WriterPullRequestFailed("knowledge writer lost its facts GitHub integration before withdrawing facts")
    if not delete_stale_facts_branch(facts_gh, facts_repository, facts_head_branch):
        raise WriterPullRequestFailed("knowledge writer could not withdraw the facts branch")


def log_skipped_publication(task_run_id: UUID, team_id: int, reason: str) -> None:
    logger.info("knowledge_writer_publish_skipped", task_run_id=str(task_run_id), team_id=team_id, reason=reason)


def settle_publication(task_run_id: UUID, *, team_id: int, has_failed: bool, failure: str | None = None) -> None:
    if not has_failed:
        return
    run = tasks_facade.get_task_run(task_run_id, team_id)
    if run is None:
        return
    draft = settled_draft(run, team_id)
    if draft is None:
        record_pull_request_failure(run.task_id, team_id, "publish_failed")
        return
    fail_draft(draft, "publish_failed", failure=failure)


def settled_draft(run: TaskRunDTO, team_id: int) -> DraftAttempt | None:
    try:
        request = stored_request(tasks_facade.read_task_state_entry(run.task_id, team_id, REQUEST_STATE_KEY))
    except ValidationError:
        logger.warning("knowledge_writer_settled_request_unreadable", task_run_id=str(run.id), team_id=team_id)
        return None
    return DraftAttempt(
        request=request,
        task_id=run.task_id,
        task_run_id=run.id,
        team_id=team_id,
        stored_content=stored_draft_content(run, team_id),
    )


def stored_draft_content(run: TaskRunDTO, team_id: int) -> DraftContent | None:
    try:
        content = draft_content_json.validate_python(
            tasks_facade.read_task_state_entry(run.task_id, team_id, DRAFT_CONTENT_STATE_KEY)
        )
    except ValidationError:
        return None
    return content if content.task_run_id == str(run.id) else None


def finish_published_pull_request(
    run: TaskRunDTO, team_id: int, writer: WriterSettings, pull_request: WriterPullRequest, *, is_final_attempt: bool
) -> PublishedPullRequest:
    published = PublishedPullRequest(repository=writer.docs_repository, number=pull_request.number)
    if not pull_request.is_review_pending:
        log_skipped_publication(run.id, team_id, "already_published")
        return published
    github = docs_github(team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if github is None:
        raise WriterPullRequestFailed("knowledge writer lost its docs GitHub integration before requesting review")
    draft = DraftAttempt(
        request=stored_request(tasks_facade.read_task_state_entry(run.task_id, team_id, REQUEST_STATE_KEY)),
        task_id=run.task_id,
        task_run_id=run.id,
        team_id=team_id,
        changed_files=published_changed_files(run, team_id, github, writer.docs_repository),
    )
    request_review_and_capture_opened(github, writer, draft, pull_request, is_final_attempt=is_final_attempt)
    return published


def published_changed_files(
    run: TaskRunDTO, team_id: int, github: GitHubIntegration, docs_repository: str
) -> list[dict]:
    base_sha = tasks_facade.read_task_state_entry(run.task_id, team_id, BASE_SHA_STATE_KEY)
    change = read_writer_change(run, team_id)
    if not isinstance(base_sha, str) or change is None:
        return []
    return changed_files_for(change, base_tree(github, docs_repository, base_sha, change.paths)) or []


def store_pull_request(task_id: UUID, team_id: int, pull_request: WriterPullRequest) -> None:
    stored = pull_request_json.dump_python(pull_request, mode="json")
    tasks_facade.update_task_state_entry(task_id, team_id, PULL_REQUEST_STATE_KEY, replace_entry_with(stored))


def request_review_and_capture_opened(
    github: GitHubIntegration,
    writer: WriterSettings,
    draft: DraftAttempt,
    pull_request: WriterPullRequest,
    *,
    is_final_attempt: bool,
) -> None:
    source = stored_source_change(
        tasks_facade.read_task_state_entry(draft.task_id, draft.team_id, SOURCE_CHANGE_STATE_KEY)
    )
    review = request_author_review(github, writer.docs_repository, pull_request.number, source.author_login)
    if not is_final_attempt and is_transient_review_failure(review):
        raise WriterPullRequestFailed(f"knowledge writer could not request the author's review: {review.status_code}")
    capture_draft(draft, outcome="opened", pull_request_url=pull_request.url, review=review)
    store_pull_request(draft.task_id, draft.team_id, replace(pull_request, is_review_pending=False))


@frozen
class _PreparedSingleRepoDraft:
    change: WriterChange
    draft: DraftAttempt
    flags: DraftFlags


def _prepare_single_repo_draft(
    run: TaskRunDTO,
    team_id: int,
    writer: WriterSettings,
    github: GitHubIntegration,
    source_change: SourceChange,
    base_sha: str,
    draft: DraftAttempt,
) -> _PreparedSingleRepoDraft | None:
    try:
        change = read_writer_change(run, team_id)
    except WriterChangeRefused as refused:
        refuse_draft(draft, refused.reason)
        return None
    if change is None:
        fail_draft(draft, "no_writer_change")
        return None
    if not change.paths:
        refuse_draft(draft, "no_changes")
        return None
    tree = base_tree(github, writer.docs_repository, base_sha, change.paths, max_text_bytes=MAX_FACTS_BLOB_BYTES)
    try:
        changed_files = changed_files_for(change, tree)
    except WriterChangeRefused as refused:
        refuse_draft(draft, refused.reason)
        return None
    if changed_files is None:
        refuse_draft(draft, "unsafe_base_entry")
        return None
    draft = replace(draft, changed_files=changed_files)
    docs_folders = docs_folders_for(writer, run.task_id, team_id)
    publication = publication_check(changed_files, docs_folders, writer.docs_repository, tree.texts, head_texts(change))
    if publication.refusal is not None:
        refuse_draft(draft, publication.refusal)
        return None
    flags = DraftFlags(
        grounding=ground_draft(
            source_github(team_id, source_change, writer.docs_repository), source_change, changed_files
        ),
        extra_pages=extra_pages(changed_files, docs_folders, routed_page_keys(run.task_id, team_id)),
        companion_flags=publication.flags,
        rules_flags=publication.rules_flags,
        unrun_enforcers=change.unrun_enforcers,
    )
    return _PreparedSingleRepoDraft(change=change, draft=replace(draft, flags=flags), flags=flags)


def _admit_single_repo_gates(
    draft: DraftAttempt,
    *,
    team_id: int,
    author_login: str | None,
    is_final_attempt: bool,
) -> bool:
    is_opening_pull_requests = open_pull_requests_flag_state(Team.objects.get(id=team_id))
    if is_opening_pull_requests is None:
        raise WriterPullRequestFailed("knowledge writer could not read the open pull requests flag")
    if not is_opening_pull_requests:
        capture_draft(draft, outcome="logged")
        record_pull_request_failure(draft.task_id, team_id, OPEN_PULL_REQUESTS_OFF)
        return False
    is_author_opted_in = author_opt_in_state(author_login)
    if is_author_opted_in is None and not is_final_attempt:
        raise WriterPullRequestFailed("knowledge writer could not read the open pull requests authors flag")
    if not is_author_opted_in:
        capture_draft(draft, outcome="logged")
        record_pull_request_failure(
            draft.task_id, team_id, AUTHOR_NOT_OPTED_IN if is_author_opted_in is False else AUTHOR_FLAG_UNREADABLE
        )
        return False
    if github_app_login() is None:
        fail_draft(draft, "no_github_app_slug")
        return False
    return True


def publish_change(
    run: TaskRunDTO, team_id: int, writer: WriterSettings, *, is_final_attempt: bool
) -> PublishedPullRequest | None:
    task_id, task_run_id = run.task_id, run.id
    request = stored_request(tasks_facade.read_task_state_entry(task_id, team_id, REQUEST_STATE_KEY))
    draft = DraftAttempt(request=request, task_id=task_id, task_run_id=task_run_id, team_id=team_id)
    github = docs_github(team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if github is None:
        logger.warning("knowledge_writer_no_docs_github_integration", team_id=team_id, task_run_id=str(task_run_id))
        fail_draft(draft, "no_github_integration")
        return None
    source_change = stored_source_change(tasks_facade.read_task_state_entry(task_id, team_id, SOURCE_CHANGE_STATE_KEY))
    base_sha = tasks_facade.read_task_state_entry(task_id, team_id, BASE_SHA_STATE_KEY)
    head_branch = tasks_facade.read_task_state_entry(task_id, team_id, HEAD_BRANCH_STATE_KEY)
    if not isinstance(base_sha, str) or not isinstance(head_branch, str):
        refuse_draft(draft, "base_not_recorded")
        return None

    prepared = _prepare_single_repo_draft(run, team_id, writer, github, source_change, base_sha, draft)
    if prepared is None:
        return None
    change, draft, flags = prepared.change, prepared.draft, prepared.flags
    store_draft_content(draft)
    if not _admit_single_repo_gates(
        draft,
        team_id=team_id,
        author_login=source_change.author_login,
        is_final_attempt=is_final_attempt,
    ):
        return None

    commit = build_commit(
        github,
        writer.docs_repository,
        change,
        base_sha,
        message=f"docs: update for {request.source_url}"[:255],
    )
    if not publish_ref(github, writer.docs_repository, head_branch, commit):
        refuse_draft(draft, "branch_moved")
        return None
    pull_request = open_pull_request(github, writer.docs_repository, request, head_branch, flags)
    if isinstance(pull_request, GitHubStepFailed):
        raise reported_step_failure(pull_request, team_id, task_run_id)
    store_pull_request(task_id, team_id, replace(pull_request, is_review_pending=True))
    tasks_facade.update_task_state_entry(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, replace_entry_with(None))
    request_review_and_capture_opened(github, writer, draft, pull_request, is_final_attempt=is_final_attempt)
    logger.info(
        "knowledge_writer_pull_request_published",
        task_id=str(task_id),
        task_run_id=str(task_run_id),
        team_id=team_id,
        pull_request_number=pull_request.number,
    )
    return PublishedPullRequest(repository=writer.docs_repository, number=pull_request.number)


def read_writer_change(run: TaskRunDTO, team_id: int) -> WriterChange | None:
    artifact = writer_change_artifact(run.artifacts)
    if artifact is None:
        return None
    content, _entry, error = tasks_facade.read_task_run_artifact(
        run.id, run.task_id, team_id, storage_path=artifact["storage_path"]
    )
    if content is None:
        raise DocsCommitFailed(f"knowledge writer could not read its change artifact: {error}")
    return parse_writer_change(content)


def refuse_draft(draft: DraftAttempt, refusal: str) -> None:
    capture_draft(draft, outcome="refused", refusal=refusal)
    refuse_publication(draft.task_id, draft.team_id, draft.task_run_id, refusal)


def fail_draft(draft: DraftAttempt, reason: str, *, failure: str | None = None) -> None:
    capture_draft(draft, outcome="failed", refusal=reason, failure=failure)
    record_pull_request_failure(draft.task_id, draft.team_id, reason)


def capture_draft(
    draft: DraftAttempt,
    *,
    outcome: DraftOutcome,
    refusal: str | None = None,
    failure: str | None = None,
    pull_request_url: str | None = None,
    review: AuthorReview | None = None,
) -> None:
    capture_writer_event(
        DRAFT_EVENT,
        team_id=draft.team_id,
        event_key=f"draft:{draft.task_run_id}:{outcome}",
        failure_log="knowledge_writer_draft_capture_failed",
        properties={
            "dedupe_id": draft.request.dedupe_id,
            "source": draft.request.source,
            "source_url": draft.request.source_url,
            "routed_page_urls": list(draft.request.suggested_page_urls),
            "task_id": str(draft.task_id),
            "outcome": outcome,
            "refusal": refusal,
            "failure": failure,
            "pull_request_url": pull_request_url,
            "review_requested": review.requested_login if review is not None else None,
            "review_request_skipped": review.skip_reason if review is not None else None,
            "review_request_status_code": review.status_code if review is not None else None,
            **draft_content_json.dump_python(draft_content(draft), mode="json"),
            "team_id": draft.team_id,
        },
    )


def capture_writer_event(event: str, *, team_id: int, event_key: str, failure_log: str, properties: dict) -> None:
    try:
        send_writer_event(event, team_id=team_id, event_key=event_key, properties=properties, raise_on_error=False)
    except Exception:
        logger.warning(failure_log, team_id=team_id, exc_info=True)


def send_writer_event(event: str, *, team_id: int, event_key: str, properties: dict, raise_on_error: bool) -> None:
    with ph_scoped_capture(raise_on_error=raise_on_error) as capture:
        capture(
            event,
            distinct_id=f"knowledge_writer:{team_id}",
            uuid=uuid.uuid5(uuid.NAMESPACE_URL, f"knowledge_writer:{event_key}"),
            properties=properties,
        )


def open_pull_request(
    github: GitHubIntegration, docs_repository: str, request: DocsRequest, head_branch: str, flags: DraftFlags
) -> WriterPullRequest | GitHubStepFailed:
    return open_or_adopt_repo_pr(
        github,
        docs_repository,
        title=f"docs: update for {request.source_url}"[:255],
        body=pull_request_body(request, flags),
        head_branch=head_branch,
        draft=not flags.is_ready_for_review,
    )


def settle_pull_request(team_id: int, repository: str, pull_request_number: int, *, timed_out: bool) -> bool:
    github = docs_github(team_id, repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        raise WriterPullRequestFailed(
            "knowledge writer lost its docs GitHub integration before settling a pull request"
        )
    listed = read_github_json(
        github, f"/repos/{repository}/pulls/{pull_request_number}", endpoint="/repos/{owner}/{repo}/pulls/{pull_number}"
    )
    approval_times = pull_request_approval_times(github, repository, pull_request_number)
    closed = closed_pull_request(github, repository, listed, is_approved=bool(approval_times), timed_out=timed_out)
    if closed is None:
        return False
    close_reason = pull_request_close_reason(github, repository, closed)
    capture_outcome(team_id, repository, closed, close_reason=close_reason, approval_times=approval_times)
    merge_commit_sha = str(closed.get("merge_commit_sha") or "") or None
    try:
        settle_derived_register_if_staged(
            team_id,
            repository,
            pull_request_number,
            merged=close_reason == "merged",
            merge_commit_sha=merge_commit_sha,
        )
    except (FactsChangeRefused, FactsError) as err:
        logger.warning(
            "knowledge_writer_derived_pr_settle_aborted",
            team_id=team_id,
            repository=repository,
            pull_request_number=pull_request_number,
            error=str(err),
        )
        capture_exception(
            err,
            {"team_id": team_id, "repository": repository, "pull_request_number": pull_request_number},
        )
    if close_reason != "merged":
        delete_writer_branch(github, team_id, repository, closed)
    return True


def read_github_json(github: GitHubIntegration, path: str, *, endpoint: str, params: dict | None = None) -> object:
    response = github.api_request("GET", path, endpoint=endpoint, params=params)
    if response.status_code != 200:
        raise WriterPullRequestFailed(f"knowledge writer could not read {endpoint}: {response.status_code}")
    return response.json()


def pull_request_approval_times(github: GitHubIntegration, repository: str, pull_request_number: int) -> list[datetime]:
    approval_times: list[datetime] = []
    for page in range(1, MAX_REVIEW_PAGES + 1):
        reviews = read_github_json(
            github,
            f"/repos/{repository}/pulls/{pull_request_number}/reviews",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/reviews",
            params={"per_page": REVIEWS_PER_PAGE, "page": page},
        )
        if not isinstance(reviews, list):
            return approval_times
        approval_times.extend(
            github_time(review["submitted_at"])
            for review in reviews
            if review.get("state") == "APPROVED"
            and review.get("submitted_at")
            and review.get("author_association") in MAINTAINER_ASSOCIATIONS
        )
        if len(reviews) < REVIEWS_PER_PAGE:
            return approval_times
    return approval_times


def closed_pull_request(
    github: GitHubIntegration, repository: str, listed: object, *, is_approved: bool, timed_out: bool
) -> dict | None:
    if not isinstance(listed, dict):
        raise WriterPullRequestFailed("knowledge writer read a pull request that is not an object")
    if listed.get("state") == "closed":
        return listed
    if not timed_out or is_approved:
        return None
    closed = github.api_request(
        "PATCH",
        f"/repos/{repository}/pulls/{listed['number']}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
        json_body={"state": "closed"},
    )
    if closed.status_code != 200:
        raise WriterPullRequestFailed(f"knowledge writer could not close a stale pull request: {closed.status_code}")
    return closed.json()


def pull_request_close_reason(github: GitHubIntegration, repository: str, closed: dict) -> CloseReason:
    if closed.get("merged") is True or closed.get("merged_at"):
        return "merged"
    issue = read_github_json(
        github,
        f"/repos/{repository}/issues/{closed['number']}",
        endpoint="/repos/{owner}/{repo}/issues/{issue_number}",
    )
    closed_by = str(((issue if isinstance(issue, dict) else {}).get("closed_by") or {}).get("login", "")).lower()
    app_login = github_app_login()
    if app_login is not None and closed_by == app_login:
        return "closed_stale"
    return "closed_by_reviewer"


def delete_writer_branch(github: GitHubIntegration, team_id: int, repository: str, closed: dict) -> None:
    head = closed.get("head") or {}
    head_branch = str(head.get("ref") or "")
    head_repository = str((head.get("repo") or {}).get("full_name", "")).lower()
    if not head_branch.startswith(HEAD_BRANCH_PREFIX) or head_repository != repository.lower():
        return
    deleted = github.api_request(
        "DELETE",
        f"/repos/{repository}/git/refs/heads/{quote(head_branch, safe='/')}",
        endpoint="/repos/{owner}/{repo}/git/refs/heads/{branch}",
    )
    if deleted.status_code in (204, 404, 422):
        return
    logger.warning(
        "knowledge_writer_closed_branch_delete_failed",
        team_id=team_id,
        pull_request_number=closed["number"],
        status_code=deleted.status_code,
    )
    capture_exception(
        WriterPullRequestFailed("knowledge writer could not delete a closed branch"),
        {"team_id": team_id, "pull_request_number": closed["number"], "status_code": deleted.status_code},
    )


def capture_outcome(
    team_id: int, repository: str, closed: dict, *, close_reason: CloseReason, approval_times: list[datetime]
) -> None:
    opened_at = github_time(closed["created_at"])
    first_approval_at = min(approval_times, default=None)
    send_writer_event(
        OUTCOME_EVENT,
        team_id=team_id,
        event_key=f"outcome:{repository.lower()}#{closed['number']}",
        raise_on_error=True,
        properties={
            "pull_request_url": closed.get("html_url"),
            "merged": close_reason == "merged",
            "approved": first_approval_at is not None,
            "hours_to_first_approval": hours_between(opened_at, first_approval_at)
            if first_approval_at is not None
            else None,
            "hours_open": hours_between(opened_at, github_time(closed["closed_at"])),
            "close_reason": close_reason,
        },
    )


def github_time(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp)


def hours_between(start: datetime, end: datetime) -> float:
    return round((end - start).total_seconds() / SECONDS_PER_HOUR, 2)
