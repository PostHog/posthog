import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Literal, assert_never
from uuid import UUID

from pydantic import TypeAdapter
from pydantic.dataclasses import dataclass

from products.tasks.backend.facade import api as tasks_facade

from ..facade.contracts import DocsRequest
from ..facade.enums import DocsChangeKind
from .routing import DOCS_PAGE_PATTERN

REQUEST_STATE_KEY = "knowledge_writer_request"
HEAD_BRANCH_STATE_KEY = "knowledge_writer_head_branch"
BASE_SHA_STATE_KEY = "knowledge_writer_base_sha"
PULL_REQUEST_STATE_KEY = "knowledge_writer_pull_request"
EXTRA_REQUESTS_STATE_KEY = "knowledge_writer_extra_requests"
EXTRA_WITHHELD_FIELDS_STATE_KEY = "knowledge_writer_extra_withheld_fields"
BATCHED_REQUEST_STATE_KEY_PREFIX = "knowledge_writer_batched_request:"
STACKED_PULL_REQUEST_STATE_KEY = "knowledge_writer_stacked_pull_request"
STACKED_ON_STATE_KEY_PREFIX = "knowledge_writer_stacked_on:"
CLOSED_TO_RERUN_STATE_KEY_PREFIX = "knowledge_writer_closed_to_rerun:"
JOINED_PULL_REQUEST_STATE_KEY = "knowledge_writer_joined_pull_request"
PULL_REQUEST_FAILURE_STATE_KEY = "knowledge_writer_pull_request_failure"
DOCS_CONTENT_ROOT_STATE_KEY = "knowledge_writer_docs_content_root"
SOURCE_CHANGE_STATE_KEY = "knowledge_writer_source_change"
ROUTED_PAGE_KEYS_STATE_KEY = "knowledge_writer_routed_page_keys"
DRAFT_CONTENT_STATE_KEY = "knowledge_writer_draft_content"
PRODUCT_SLUG_STATE_KEY = "knowledge_writer_product_slug"
FACTS_BASE_SHA_STATE_KEY = "knowledge_writer_facts_base_sha"
FACTS_BASE_BRANCH_STATE_KEY = "knowledge_writer_facts_base_branch"
FACTS_HEAD_BRANCH_STATE_KEY = "knowledge_writer_facts_head_branch"
FACTS_RUN_ID_STATE_KEY = "knowledge_writer_facts_run_id"
PUBLISH_STAGE_STATE_KEY = "knowledge_writer_publish_stage"
FACTS_PULL_REQUEST_STATE_KEY = "knowledge_writer_facts_pull_request"
STAGED_FACTS_CHANGE_STATE_KEY = "knowledge_writer_staged_facts_change"
# Written only by the held-request intake this release removed; delete once no task state holds it.
LEGACY_HELD_REQUESTS_STATE_KEY = "knowledge_writer_held_requests"
REQUEST_FIELDS_OLDER_RELEASES_REJECT = frozenset(
    {"product_slug", "facts_base_sha", "facts_branch", "triaged_facts", "source_paths", "source_title"}
)
SOURCE_CHANGE_FIELDS = frozenset(
    {"source_repository", "source_commit_sha", "source_author_login", "source_paths", "source_title"}
)
CONVENTIONAL_COMMIT_PREFIX = re.compile(r"^\w+(\([^)]*\))?!?:\s*")


@dataclass(frozen=True)
class WriterPullRequest:
    number: int
    url: str
    head_branch: str
    is_review_pending: bool = False


@dataclass(frozen=True)
class StackedPullRequest:
    number: int
    head_branch: str
    head_sha: str


@dataclass(frozen=True)
class SourceChange:
    repository: str | None = None
    commit_sha: str | None = None
    author_login: str | None = None
    paths: tuple[str, ...] = ()
    title: str | None = None


@dataclass(frozen=True, kw_only=True)
class DraftContent:
    task_run_id: str
    files: list[dict]
    changed_file_count: int
    are_files_truncated: bool
    extra_pages: list[str] | None
    unsupported_lines: list[str] | None
    grounding_ran: bool | None
    companion_flags: list[str] | None
    unrun_enforcers: list[str] | None


@dataclass(frozen=True, kw_only=True)
class StagedFactsChangePointer:
    storage_path: str
    task_run_id: str
    run_id: str
    product: str
    docs_repository: str
    docs_pull_request_number: int
    facts_repository: str
    facts_branch: str
    facts_pull_request_number: int | None = None
    facts_head_branch: str | None = None
    settled: bool = False
    verified_sha256: str = ""
    facts_base_sha: str | None = None
    source_repository: str | None = None
    source_commit_sha: str | None = None
    settlement_status: Literal["pending", "merged", "closed", "aborted"] = "pending"
    settle_error: str | None = None


request_json = TypeAdapter(DocsRequest)
extra_requests_json = TypeAdapter(tuple[DocsRequest, ...])
pull_request_json = TypeAdapter(WriterPullRequest)
stacked_pull_request_json = TypeAdapter(StackedPullRequest)
source_change_json = TypeAdapter(SourceChange)
draft_content_json = TypeAdapter(DraftContent)
staged_facts_pointer_json = TypeAdapter(StagedFactsChangePointer)


def stored_request(entry: object) -> DocsRequest:
    if isinstance(entry, dict):
        # TODO: remove once writer tasks stored before skip_judge was dropped have all published.
        entry = {key: value for key, value in entry.items() if key != "skip_judge"}
    return request_json.validate_python(entry)


def source_change_of(request: DocsRequest) -> SourceChange:
    return SourceChange(
        repository=request.source_repository,
        commit_sha=request.source_commit_sha,
        author_login=request.source_author_login,
        paths=request.source_paths,
        title=request.source_title,
    )


def source_urls_of(requests: Sequence[DocsRequest]) -> list[str]:
    return list(dict.fromkeys(request.source_url for request in requests))


def source_authors_of(requests: Sequence[DocsRequest]) -> list[str | None]:
    return list(dict.fromkeys(request.source_author_login for request in requests))


def change_title(requests: Sequence[DocsRequest], changed_page_keys: Sequence[str]) -> str:
    extra_source_count = len(source_urls_of(requests)) - 1
    subject = change_subject(requests[0], changed_page_keys)
    if extra_source_count == 0:
        return f"docs: {subject}"[:255]
    return f"docs: {subject} and {extra_source_count} more"[:255]


def change_subject(request: DocsRequest, changed_page_keys: Sequence[str]) -> str:
    title_subject = CONVENTIONAL_COMMIT_PREFIX.sub("", request.source_title or "").strip()
    if title_subject:
        return with_repository_name(title_subject, request)
    verb = change_verb(request.change_kind)
    page_keys = list(changed_page_keys) or suggested_page_keys(request)
    if not page_keys:
        return with_repository_name(f"{verb} docs", request)
    if len(page_keys) == 1:
        return f"{verb} {page_keys[0]}"
    return f"{verb} {page_keys[0]} and {len(page_keys) - 1} other pages"


def suggested_page_keys(request: DocsRequest) -> list[str]:
    return [match.group(1).strip("/") for url in request.suggested_page_urls if (match := DOCS_PAGE_PATTERN.match(url))]


def with_repository_name(subject: str, request: DocsRequest) -> str:
    if request.source_repository is None:
        return subject
    return f"{subject} ({request.source_repository.split('/')[-1]})"


def change_verb(change_kind: DocsChangeKind) -> str:
    match change_kind:
        case DocsChangeKind.UPDATE:
            return "update"
        case DocsChangeKind.CREATE:
            return "add"
        case DocsChangeKind.REMOVE:
            return "remove"
        case DocsChangeKind.REVIEW_EXISTING:
            return "review"
        case _:
            assert_never(change_kind)


def older_release_request_json(request: DocsRequest) -> str:
    return request_json.dump_json(request, exclude=set(REQUEST_FIELDS_OLDER_RELEASES_REJECT)).decode()


def withheld_fields(request: DocsRequest) -> dict[str, Any]:
    return request_json.dump_python(request, mode="json", include=set(REQUEST_FIELDS_OLDER_RELEASES_REJECT))


def with_withheld_fields(request: DocsRequest, fields: object) -> DocsRequest:
    if not isinstance(fields, dict):
        return request
    return request_json.validate_python(
        {
            **request_json.dump_python(request),
            **{name: value for name, value in fields.items() if name in REQUEST_FIELDS_OLDER_RELEASES_REJECT},
        }
    )


def stored_source_change(entry: object) -> SourceChange:
    if not isinstance(entry, dict):
        return SourceChange()
    return source_change_json.validate_python(entry)


def task_request(task_id: UUID, team_id: int) -> DocsRequest:
    request = stored_request(tasks_facade.read_task_state_entry(task_id, team_id, REQUEST_STATE_KEY))
    docs_content_root = tasks_facade.read_task_state_entry(task_id, team_id, DOCS_CONTENT_ROOT_STATE_KEY)
    stored_change = tasks_facade.read_task_state_entry(task_id, team_id, SOURCE_CHANGE_STATE_KEY)
    source_change = (
        stored_source_change(stored_change) if isinstance(stored_change, dict) else source_change_of(request)
    )
    return replace(
        request,
        docs_content_root=docs_content_root if isinstance(docs_content_root, str) else None,
        source_repository=source_change.repository,
        source_commit_sha=source_change.commit_sha,
        source_author_login=source_change.author_login,
        source_paths=source_change.paths,
        source_title=source_change.title,
    )


def extra_requests(task_id: UUID, team_id: int) -> tuple[DocsRequest, ...]:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, EXTRA_REQUESTS_STATE_KEY)
    if not isinstance(stored, list):
        return ()
    requests = tuple(stored_request(entry) for entry in stored)
    stored_fields = tasks_facade.read_task_state_entry(task_id, team_id, EXTRA_WITHHELD_FIELDS_STATE_KEY)
    if not isinstance(stored_fields, list) or len(stored_fields) != len(requests):
        return requests
    return tuple(with_withheld_fields(request, fields) for request, fields in zip(requests, stored_fields))


def batched_request_state_key(dedupe_id: str) -> str:
    return f"{BATCHED_REQUEST_STATE_KEY_PREFIX}{dedupe_id}"


def stacked_on_state_key(docs_repository: str, pull_request_number: int) -> str:
    return f"{STACKED_ON_STATE_KEY_PREFIX}{docs_repository.lower()}#{pull_request_number}"


def closed_to_rerun_state_key(docs_repository: str, pull_request_number: int) -> str:
    return f"{CLOSED_TO_RERUN_STATE_KEY_PREFIX}{docs_repository.lower()}#{pull_request_number}"


def task_requests(task_id: UUID, team_id: int) -> tuple[DocsRequest, ...]:
    return (task_request(task_id, team_id), *extra_requests(task_id, team_id))
