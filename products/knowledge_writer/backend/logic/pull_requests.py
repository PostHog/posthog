import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import quote, urlparse
from uuid import UUID

from django.conf import settings
from django.utils import timezone

import requests
import structlog
from pydantic import ValidationError

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.egress.limiter.policies import Priority
from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationManager
from posthog.models.integration import GitHubIntegration, GitHubIntegrationError
from posthog.models.team import Team
from posthog.ph_client import ph_scoped_capture

from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

from ..facade.contracts import DocsRequest
from ..facade.enums import DocsRequestSource
from ..feature_flags import (
    draft_findings_flag_state,
    open_pull_requests_author_flag_state,
    open_pull_requests_flag_state,
)
from ..settings import WriterSettings, configured_writer_user_id, docs_source_for, writer_settings
from .docs_pages import (
    DOCS_SOURCE_EXTENSIONS,
    CompanionCheck,
    PatchMismatch,
    ancestor_directories,
    changed_file_entry,
    changed_file_status,
    changed_page_keys,
    companion_check,
    decoded_text,
    docs_folder_page_key,
    extra_pages,
    is_companion_path,
    is_editable_base_mode,
)
from .draft_findings import FindingDelivery, deliver_findings
from .grounding import GROUNDING_NOT_RUN, MAX_GROUNDED_LINES, GroundingResult, ground_draft
from .launch import HEAD_BRANCH_PREFIX, is_docs_feedback_head_branch, replace_entry_with
from .records import (
    BASE_SHA_STATE_KEY,
    DOCS_CONTENT_ROOT_STATE_KEY,
    DRAFT_CONTENT_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    JOINED_PULL_REQUEST_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    ROUTED_PAGE_KEYS_STATE_KEY,
    STACKED_PULL_REQUEST_STATE_KEY,
    DraftContent,
    SourceChange,
    StackedPullRequest,
    WriterPullRequest,
    change_title,
    closed_to_rerun_state_key,
    draft_content_json,
    pull_request_json,
    source_authors_of,
    source_change_of,
    source_urls_of,
    stacked_pull_request_json,
    task_requests,
)
from .routing import SOURCE_REPOSITORY
from .server_commit import (
    DIRECTORY_MODE,
    BaseEntry,
    BaseTree,
    DocsCommit,
    DocsCommitFailed,
    base_tree,
    branch_holds_commit,
    build_commit,
    publish_ref,
    update_ref,
)
from .writer_change import (
    WriterChange,
    WriterChangeRefused,
    docs_folders_of,
    parse_writer_change,
    writer_change_artifact,
)

logger = structlog.get_logger(__name__)

GITHUB_READ_ERRORS = (
    requests.RequestException,
    GitHubIntegrationError,
    GitHubRateLimitError,
    GitHubEgressBudgetExhausted,
)

LINK_BACK_START = "<!-- knowledge-writer-sources -->"
LINK_BACK_END = "<!-- /knowledge-writer-sources -->"
LINK_BACK_PATTERN = re.compile(f"{re.escape(LINK_BACK_START)}\\n?(.*?){re.escape(LINK_BACK_END)}", re.DOTALL)
PULL_REQUESTS_PER_PAGE = 100
MAX_PULL_REQUEST_PAGES = 20
OPEN_PULL_REQUESTS_PER_QUERY = 50
OPEN_PULL_REQUEST_FILES = 100
GITHUB_REST_PULL_REQUEST_FILES_LIMIT = 3000
MAX_PULL_REQUEST_FILE_PAGES = GITHUB_REST_PULL_REQUEST_FILES_LIMIT // OPEN_PULL_REQUEST_FILES
MAX_OPEN_PULL_REQUEST_QUERIES = 40
OPEN_PULL_REQUESTS_QUERY = """
query($owner: String!, $name: String!, $first: Int!, $after: String, $files: Int!, $reviews: Int!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequests(states: OPEN, first: $first, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        url
        body
        headRefName
        headRefOid
        baseRefName
        authorAssociation
        author { __typename login }
        headRepository { nameWithOwner }
        files(first: $files) { pageInfo { hasNextPage } nodes { path changeType } }
        reviews(states: APPROVED, first: $reviews) { pageInfo { hasNextPage } nodes { authorAssociation } }
      }
    }
  }
}
"""
DRAFT_STATE_MUTATION = """
mutation($pullRequest: ID!) {{
  {mutation_name}(input: {{pullRequestId: $pullRequest}}) {{ pullRequest {{ isDraft }} }}
}}
"""
DRAFT_EVENT = "knowledge_writer draft"
OUTCOME_EVENT = "knowledge_writer outcome"
REVIEWS_PER_PAGE = 100
MAX_REVIEW_PAGES = 10
COMMITS_PER_PAGE = 100
SECONDS_PER_HOUR = 3600
DRAFT_FILE_PATCH_CHARACTERS = 4_000
DRAFT_PATCH_BUDGET_CHARACTERS = 60_000
MAX_DRAFTED_FILES = 200
MAX_DRAFTED_ENFORCERS = 50
OPEN_PULL_REQUESTS_OFF = "open_pull_requests_off"
AUTHOR_NOT_OPTED_IN = "author_not_opted_in"
AUTHOR_FLAG_UNREADABLE = "author_flag_unreadable"
NO_HUMAN_AUTHOR = "no_human_author"
REVIEW_REQUEST_FAILED = "review_request_failed"
PAGE_LEFT_UNCHANGED = "page_left_unchanged"
REVIEW_REQUEST_REJECTED = "review_request_rejected"
STACKED_PULL_REQUEST_CLOSED = "stacked_pull_request_closed"
STACKED_PULL_REQUEST_MOVED = "stacked_pull_request_moved"
STACK_REFUSALS = (STACKED_PULL_REQUEST_CLOSED, STACKED_PULL_REQUEST_MOVED)
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
TITLE_PAGE_STATUSES = frozenset({"added", "modified", "removed"})
DraftOutcome = Literal["refused", "logged", "opened", "joined", "failed", "left"]
STALE_AFTER = timedelta(days=7)
CloseReason = Literal["merged", "closed_by_reviewer", "closed_stale", "closed_to_rerun"]
MAX_LISTED_UNSUPPORTED_LINES = 50
MAX_LISTED_LINE_CHARACTERS = 300
MAX_LISTED_COMPANION_FLAGS = 50
MAX_PULL_REQUEST_BODY_BYTES = 65_536
HERO_IMAGE_URL = "https://raw.githubusercontent.com/PostHog/pr-assets/00b66e36022a4466c051b5736984156d9d765998/2026/12/97642af0-0125-4c19-b749-2be3298ff0c4.png"


def link_back_block(source_urls: list[str]) -> str:
    lines = [f"- {source_url}" for source_url in source_urls]
    return "\n".join([LINK_BACK_START, *lines, LINK_BACK_END])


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


def pull_request_body(requests: Sequence[DocsRequest], flags: DraftFlags) -> str:
    return "\n\n".join([*introduction(requests), *flag_sections(flags), link_back_block(source_urls_of(requests))])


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


def has_docs_feedback(requests: Sequence[DocsRequest]) -> bool:
    return any(request.source == DocsRequestSource.DOCS_FEEDBACK for request in requests)


def listed_companion_flags(flags: DraftFlags) -> tuple[str, ...]:
    return (*flags.rules_flags, *flags.companion_flags[:MAX_LISTED_COMPANION_FLAGS])


def flag_sections(flags: DraftFlags) -> list[str]:
    if flags.is_ready_for_review:
        return []
    return ["This is a draft. Check what is listed below before you mark it ready for review.", *flag_details(flags)]


def joined_flag_sections(source_urls: list[str], flags: DraftFlags) -> list[str]:
    if flags.is_ready_for_review:
        return []
    listed_urls = ", ".join(source_urls)
    return [f"Check what is listed below for the change from {listed_urls} before you merge.", *flag_details(flags)]


def joined_flag_summary(source_urls: list[str], flags: DraftFlags) -> list[str]:
    if flags.is_ready_for_review:
        return []
    return [flag_summary_line(source_urls)]


def flag_summary_line(source_urls: list[str]) -> str:
    listed_urls = ", ".join(source_urls)
    return f"Check the change from {listed_urls} before you merge. Its flag list does not fit in this description."


def is_body_within_limit(body: str) -> bool:
    return len(body.encode()) <= MAX_PULL_REQUEST_BODY_BYTES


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


def listed_line(line: str) -> str:
    if len(line) <= MAX_LISTED_LINE_CHARACTERS:
        return line
    return f"{line[:MAX_LISTED_LINE_CHARACTERS]}..."


def fenced_block(lines: tuple[str, ...]) -> str:
    longest_backtick_run = max((len(run) for line in lines for run in re.findall(r"`+", line)), default=0)
    fence = "`" * max(3, longest_backtick_run + 1)
    return "\n".join([f"{fence}text", *lines, fence])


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


def source_github_by_change(
    team_id: int, requests: Sequence[DocsRequest], docs_repository: str
) -> dict[SourceChange, GitHubIntegration | None]:
    return {
        source: source_github(team_id, source, docs_repository)
        for source in (source_change_of(request) for request in requests)
    }


def github_app_login() -> str | None:
    slug = settings.GITHUB_APP_SLUG
    return f"{slug}[bot]".lower() if slug else None


def writer_pull_request(listed: dict, docs_repository: str, app_login: str | None) -> WriterPullRequest | None:
    head = listed.get("head") or {}
    return writer_pull_request_of(
        number=listed["number"],
        url=listed["html_url"],
        head_branch=head.get("ref", ""),
        author_login=str((listed.get("user") or {}).get("login", "")),
        head_repository=str((head.get("repo") or {}).get("full_name", "")),
        body=listed.get("body") or "",
        docs_repository=docs_repository,
        app_login=app_login,
    )


def listed_writer_pull_request(node: dict, docs_repository: str, app_login: str | None) -> WriterPullRequest | None:
    author = node.get("author") or {}
    login = str(author.get("login", ""))
    return writer_pull_request_of(
        number=node["number"],
        url=node["url"],
        head_branch=node.get("headRefName", ""),
        author_login=f"{login}[bot]" if author.get("__typename") == "Bot" else login,
        head_repository=str((node.get("headRepository") or {}).get("nameWithOwner", "")),
        body=node.get("body") or "",
        docs_repository=docs_repository,
        app_login=app_login,
    )


def stackable_pull_request(node: dict, docs_repository: str, default_branch: str) -> StackedPullRequest | None:
    head_repository = str((node.get("headRepository") or {}).get("nameWithOwner", ""))
    is_by_trusted_person = (node.get("author") or {}).get("__typename") == "User" and node[
        "authorAssociation"
    ] in MAINTAINER_ASSOCIATIONS
    if not is_by_trusted_person or node["baseRefName"] != default_branch:
        return None
    if head_repository.lower() != docs_repository.lower():
        return None
    return StackedPullRequest(number=node["number"], head_branch=node["headRefName"], head_sha=node["headRefOid"])


def writer_pull_request_of(
    *,
    number: int,
    url: str,
    head_branch: str,
    author_login: str,
    head_repository: str,
    body: str,
    docs_repository: str,
    app_login: str | None,
) -> WriterPullRequest | None:
    if app_login is None or author_login.lower() != app_login:
        return None
    if head_repository.lower() != docs_repository.lower() or not head_branch.startswith(HEAD_BRANCH_PREFIX):
        return None
    if LINK_BACK_START not in body:
        return None
    return WriterPullRequest(number=number, url=url, head_branch=head_branch)


class OpenPullRequestsUnavailable(Exception):
    pass


def is_transient_status(status_code: int) -> bool:
    return status_code >= 500 or status_code == 429


@frozen
class OpenDocsPullRequest:
    writer_pull_request: WriterPullRequest | None
    stackable: StackedPullRequest | None
    stacked_base_branch: str | None
    head_sha: str
    is_approved: bool
    changed_paths: tuple[str, ...]
    has_unlisted_paths: bool
    body: str


@frozen
class PullRequestPaths:
    changed_paths: tuple[str, ...]
    has_unlisted_paths: bool


@frozen
class JoinedPullRequest:
    pull_request: WriterPullRequest
    head_sha: str


@frozen
class JoinedSourceLink:
    joined_body: str
    added_text: str
    replaced_text: str


@frozen
class JoinedEdits:
    pull_request_number: int
    pull_request_node_id: str
    source_link: JoinedSourceLink | None
    is_newly_draft: bool


@frozen
class PageClaim:
    joined: JoinedPullRequest | None = None
    stacked: StackedPullRequest | None = None

    @property
    def start_sha(self) -> str | None:
        if self.joined is not None:
            return self.joined.head_sha
        return self.stacked.head_sha if self.stacked is not None else None


FREE_PAGES = PageClaim()


def open_docs_pull_requests(writer: WriterSettings) -> list[OpenDocsPullRequest] | None:
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        return None
    owner, name = writer.docs_repository.split("/", 1)
    app_login = github_app_login()
    found: list[OpenDocsPullRequest] = []
    after: str | None = None
    for _query in range(MAX_OPEN_PULL_REQUEST_QUERIES):
        repository = open_pull_requests_page(github, owner, name, after)
        if repository is None:
            return None
        listing, default_branch = repository["pullRequests"], repository["defaultBranchRef"]["name"]
        for node in listing["nodes"]:
            writer_pull_request = listed_writer_pull_request(node, writer.docs_repository, app_login)
            stackable = stackable_pull_request(node, writer.docs_repository, default_branch)
            if writer_pull_request is None and stackable is None:
                continue
            pull_request_paths = changed_paths_of(github, writer.docs_repository, node)
            if pull_request_paths is None:
                return None
            found.append(
                OpenDocsPullRequest(
                    writer_pull_request=writer_pull_request,
                    stackable=stackable,
                    stacked_base_branch=None if node["baseRefName"] == default_branch else node["baseRefName"],
                    head_sha=node["headRefOid"],
                    is_approved=is_listed_approved(github, writer.docs_repository, node, writer_pull_request),
                    changed_paths=pull_request_paths.changed_paths,
                    has_unlisted_paths=pull_request_paths.has_unlisted_paths,
                    body=node.get("body") or "",
                )
            )
        if not listing["pageInfo"]["hasNextPage"]:
            return found
        after = listing["pageInfo"]["endCursor"]
    logger.warning("knowledge_writer_open_pull_requests_truncated", queries=MAX_OPEN_PULL_REQUEST_QUERIES)
    return None


def open_pull_requests_page(github: GitHubIntegration, owner: str, name: str, after: str | None) -> dict | None:
    try:
        listing_reply = github._gh_graphql(
            OPEN_PULL_REQUESTS_QUERY,
            {
                "owner": owner,
                "name": name,
                "first": OPEN_PULL_REQUESTS_PER_QUERY,
                "after": after,
                "files": OPEN_PULL_REQUEST_FILES,
                "reviews": REVIEWS_PER_PAGE,
            },
            endpoint="/graphql:knowledgeWriterOpenPullRequests",
        )
    except GITHUB_READ_ERRORS as error:
        status_code = getattr(error, "status_code", None)
        if status_code is not None and not is_transient_status(status_code):
            logger.warning("knowledge_writer_open_pull_requests_failed", status_code=status_code)
            return None
        logger.warning("knowledge_writer_open_pull_requests_deferred", error_type=type(error).__name__)
        raise OpenPullRequestsUnavailable(type(error).__name__) from error
    repository = listing_reply.get("repository") or {}
    listing = repository.get("pullRequests")
    default_branch = (repository.get("defaultBranchRef") or {}).get("name")
    if listing is None or default_branch is None or not is_complete_listing(listing):
        logger.warning("knowledge_writer_open_pull_requests_deferred", error_type="partial_listing")
        raise OpenPullRequestsUnavailable("partial_listing")
    return repository


def is_complete_listing(listing: dict) -> bool:
    nodes = listing.get("nodes")
    return nodes is not None and None not in nodes


def is_complete_connection(connection: dict | None) -> bool:
    return connection is not None and connection.get("nodes") is not None and None not in connection["nodes"]


def is_listed_approved(
    github: GitHubIntegration, docs_repository: str, node: dict, writer_pull_request: WriterPullRequest | None
) -> bool:
    if is_complete_connection(node.get("reviews")):
        reviews = node["reviews"]
        is_maintainer_approved = any(
            review["authorAssociation"] in MAINTAINER_ASSOCIATIONS for review in reviews["nodes"]
        )
        if is_maintainer_approved or not reviews["pageInfo"]["hasNextPage"]:
            return is_maintainer_approved
    if writer_pull_request is None:
        return False
    try:
        return pull_request_approvals(github, docs_repository, writer_pull_request.number).is_approved
    except (WriterPullRequestFailed, *GITHUB_READ_ERRORS) as error:
        logger.warning("knowledge_writer_open_pull_requests_deferred", error_type=type(error).__name__)
        raise OpenPullRequestsUnavailable(type(error).__name__) from error


def changed_paths_of(github: GitHubIntegration, docs_repository: str, node: dict) -> PullRequestPaths | None:
    if not is_complete_connection(node.get("files")):
        return paths_of_unlisted_files(github, docs_repository, node["number"])
    changed_files = node["files"]["nodes"]
    is_every_file_listed = not node["files"]["pageInfo"]["hasNextPage"]
    if is_every_file_listed and not any(changed["changeType"] == "RENAMED" for changed in changed_files):
        return PullRequestPaths(
            changed_paths=tuple(changed["path"] for changed in changed_files), has_unlisted_paths=False
        )
    return pull_request_paths(github, docs_repository, node["number"])


def paths_of_unlisted_files(github: GitHubIntegration, docs_repository: str, number: int) -> PullRequestPaths:
    unlisted_paths = pull_request_paths(github, docs_repository, number)
    if unlisted_paths is None:
        logger.warning("knowledge_writer_open_pull_requests_deferred", error_type="partial_listing")
        raise OpenPullRequestsUnavailable("partial_listing")
    return unlisted_paths


def pull_request_paths(github: GitHubIntegration, docs_repository: str, number: int) -> PullRequestPaths | None:
    changed_paths: list[str] = []
    for page in range(1, MAX_PULL_REQUEST_FILE_PAGES + 1):
        changed_files = pull_request_files_page(github, docs_repository, number, page)
        if changed_files is None:
            return None
        changed_paths.extend(paths_of_changed_files(changed_files))
        if len(changed_files) < OPEN_PULL_REQUEST_FILES:
            return PullRequestPaths(changed_paths=tuple(changed_paths), has_unlisted_paths=False)
    return PullRequestPaths(changed_paths=tuple(changed_paths), has_unlisted_paths=True)


def paths_of_changed_files(changed_files: Sequence[dict]) -> tuple[str, ...]:
    return tuple(
        path for changed in changed_files for path in (changed["filename"], changed.get("previous_filename")) if path
    )


def pull_request_files_page(
    github: GitHubIntegration, docs_repository: str, number: int, page: int
) -> list[dict] | None:
    try:
        response = github.api_request(
            "GET",
            f"/repos/{docs_repository}/pulls/{number}/files",
            endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/files",
            params={"per_page": OPEN_PULL_REQUEST_FILES, "page": page},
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
    return response.json()


def open_writer_pull_requests(writer: WriterSettings) -> list[WriterPullRequest] | None:
    open_pull_requests = open_docs_pull_requests(writer)
    if open_pull_requests is None:
        return None
    return [listed.writer_pull_request for listed in open_pull_requests if listed.writer_pull_request is not None]


def open_pull_request_page_claim(
    routed_page_keys: frozenset[str],
    open_pull_requests: Sequence[OpenDocsPullRequest],
    docs_folders: tuple[str, ...],
    source_urls: list[str],
    is_docs_feedback: bool,
) -> PageClaim:
    overlapping = [
        listed
        for listed in open_pull_requests
        if listed.has_unlisted_paths
        or any(docs_folder_page_key(path, docs_folders) in routed_page_keys for path in listed.changed_paths)
    ]
    writer_overlapping = [listed for listed in overlapping if listed.writer_pull_request is not None]
    if len(writer_overlapping) == 1 and is_joinable(writer_overlapping[0], source_urls, is_docs_feedback):
        return joining_claim(writer_overlapping[0], open_pull_requests)
    stackable_overlapping = [listed for listed in overlapping if listed.stackable is not None]
    if len(stackable_overlapping) == 1 and not stackable_overlapping[0].has_unlisted_paths:
        return PageClaim(stacked=stackable_overlapping[0].stackable)
    return FREE_PAGES


def is_joinable(listed: OpenDocsPullRequest, source_urls: list[str], is_docs_feedback: bool) -> bool:
    if listed.writer_pull_request is None:
        return False
    return (
        not listed.is_approved
        and not listed.has_unlisted_paths
        and has_room_to_join(listed.body, source_urls)
        and is_docs_feedback_head_branch(listed.writer_pull_request.head_branch) == is_docs_feedback
    )


def joining_claim(listed: OpenDocsPullRequest, open_pull_requests: Sequence[OpenDocsPullRequest]) -> PageClaim:
    if listed.writer_pull_request is None:
        return FREE_PAGES
    joined = JoinedPullRequest(pull_request=listed.writer_pull_request, head_sha=listed.head_sha)
    if listed.stacked_base_branch is None:
        return PageClaim(joined=joined)
    base = next(
        (
            other.stackable
            for other in open_pull_requests
            if other.stackable is not None and other.stackable.head_branch == listed.stacked_base_branch
        ),
        None,
    )
    return PageClaim(joined=joined, stacked=base) if base is not None else FREE_PAGES


class WriterPullRequestFailed(Exception):
    pass


@dataclass(frozen=True)
class GitHubStepFailed:
    step: str
    status_code: int | None


def github_step_failed(step: str, response: dict) -> GitHubStepFailed:
    status_code = response.get("status_code")
    return GitHubStepFailed(step=step, status_code=status_code if isinstance(status_code, int) else None)


@dataclass(frozen=True)
class PublishedPullRequest:
    repository: str
    number: int


def open_pull_request_for_run(
    task_run_id: UUID, *, team_id: int, is_final_attempt: bool = True
) -> PublishedPullRequest | None:
    writer = writer_settings()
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
    return publish_change(run, team_id, writer, is_final_attempt=is_final_attempt)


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


@dataclass(frozen=True)
class DraftAttempt:
    requests: tuple[DocsRequest, ...]
    task_id: UUID
    task_run_id: UUID
    team_id: int
    changed_files: list[dict] = field(default_factory=list)
    flags: DraftFlags | None = None
    stored_content: DraftContent | None = None


def settled_draft(run: TaskRunDTO, team_id: int) -> DraftAttempt | None:
    try:
        requests = task_requests(run.task_id, team_id)
    except ValidationError:
        logger.warning("knowledge_writer_settled_request_unreadable", task_run_id=str(run.id), team_id=team_id)
        return None
    return DraftAttempt(
        requests=requests,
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
    if content.task_run_id != str(run.id):
        return None
    return content


def finish_published_pull_request(
    run: TaskRunDTO, team_id: int, writer: WriterSettings, pull_request: WriterPullRequest, *, is_final_attempt: bool
) -> PublishedPullRequest:
    outcome: DraftOutcome = "joined" if stored_joined_pull_request(run.task_id, team_id) is not None else "opened"
    published = PublishedPullRequest(repository=writer.docs_repository, number=pull_request.number)
    if not pull_request.is_review_pending:
        log_skipped_publication(run.id, team_id, "already_published")
        return published
    github = docs_github(team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if github is None:
        raise WriterPullRequestFailed("knowledge writer lost its docs GitHub integration before requesting review")
    draft = DraftAttempt(
        requests=task_requests(run.task_id, team_id),
        task_id=run.task_id,
        task_run_id=run.id,
        team_id=team_id,
        changed_files=published_changed_files(run, team_id, github, writer.docs_repository),
    )
    request_review_and_capture(github, writer, draft, pull_request, outcome=outcome, is_final_attempt=is_final_attempt)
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


def stored_stacked_pull_request(task_id: UUID, team_id: int) -> StackedPullRequest | None:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, STACKED_PULL_REQUEST_STATE_KEY)
    return stacked_pull_request_json.validate_python(stored) if isinstance(stored, dict) else None


def stacked_base_refusal(
    github: GitHubIntegration, docs_repository: str, stacked: StackedPullRequest | None
) -> str | None:
    if stacked is None:
        return None
    listed = read_pull_request(github, docs_repository, stacked.number)
    if listed.get("state") != "open":
        return STACKED_PULL_REQUEST_CLOSED
    if listed["head"]["sha"] == stacked.head_sha:
        return None
    compared = read_github_json(
        github,
        f"/repos/{docs_repository}/compare/{stacked.head_sha}...{listed['head']['sha']}",
        endpoint="/repos/{owner}/{repo}/compare/{basehead}",
    )
    is_head_kept = isinstance(compared, dict) and compared.get("status") == "ahead"
    return None if is_head_kept else STACKED_PULL_REQUEST_MOVED


def is_stack_refused(task_id: UUID, team_id: int) -> bool:
    return tasks_facade.read_task_state_entry(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY) in STACK_REFUSALS


def stored_published_pull_request(task_id: UUID, team_id: int) -> WriterPullRequest | None:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, PULL_REQUEST_STATE_KEY)
    return pull_request_json.validate_python(stored) if isinstance(stored, dict) else None


def stacked_task_ids_by_pull_request(writer: WriterSettings) -> dict[int, set[UUID]]:
    task_ids_by_number: dict[int, set[UUID]] = {}
    for task_id in tasks_facade.owner_origin_task_ids_with_state_entry(
        team_id=writer.team_id,
        created_by_id=writer.user_id,
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        key=STACKED_PULL_REQUEST_STATE_KEY,
    ):
        published = stored_published_pull_request(task_id, writer.team_id)
        if published is not None:
            task_ids_by_number.setdefault(published.number, set()).add(task_id)
    return task_ids_by_number


def is_stacked_rerun_wanted(task_id: UUID, writer: WriterSettings) -> bool:
    stacked = stored_stacked_pull_request(task_id, writer.team_id)
    if stacked is None:
        return True
    published = stored_published_pull_request(task_id, writer.team_id)
    if published is None:
        return is_stack_refused(task_id, writer.team_id)
    github = writer_docs_github(writer)
    base = read_pull_request(github, writer.docs_repository, stacked.number)
    if base["state"] != "closed":
        return False
    listed = read_pull_request(github, writer.docs_repository, published.number)
    if listed.get("merged_at"):
        is_merged_into_stack = listed["base"]["ref"] == stacked.head_branch
        return is_merged_into_stack and not is_landed_by(base, listed["merged_at"])
    if listed["state"] == "closed":
        return github_time(listed["closed_at"]) >= github_time(base["closed_at"])
    return True


def is_landed_by(base: dict, merged_into_base_at: str) -> bool:
    return bool(base.get("merged_at")) and github_time(base["merged_at"]) >= github_time(merged_into_base_at)


def writer_docs_github(writer: WriterSettings) -> GitHubIntegration:
    github = docs_github(writer.team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        raise WriterPullRequestFailed("knowledge writer lost its docs GitHub integration")
    return github


def close_pull_request_to_rerun(task_id: UUID, writer: WriterSettings) -> None:
    published = stored_published_pull_request(task_id, writer.team_id)
    if published is None:
        return
    github = writer_docs_github(writer)
    if read_pull_request(github, writer.docs_repository, published.number)["state"] == "closed":
        return
    tasks_facade.update_task_state_entry(
        task_id,
        writer.team_id,
        closed_to_rerun_state_key(writer.docs_repository, published.number),
        replace_entry_with(True),
    )
    close_pull_request(github, writer.docs_repository, published.number)


def stored_joined_pull_request(task_id: UUID, team_id: int) -> WriterPullRequest | None:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, JOINED_PULL_REQUEST_STATE_KEY)
    if not isinstance(stored, dict):
        return None
    return pull_request_json.validate_python(stored)


def log_draft(draft: DraftAttempt, team: Team, writer: WriterSettings, reason: str) -> None:
    findings = (
        deliver_findings(
            source_github_by_change(draft.team_id, draft.requests, writer.docs_repository),
            draft_content(draft),
            routed_page_urls_of(draft.requests),
            task_id=draft.task_id,
            team_id=draft.team_id,
        )
        if draft_findings_flag_state(team)
        else []
    )
    capture_draft(draft, outcome="logged", findings=findings)
    record_pull_request_failure(draft.task_id, draft.team_id, reason)


def routed_page_urls_of(requests: Sequence[DocsRequest]) -> list[str]:
    return list(dict.fromkeys(url for request in requests for url in request.suggested_page_urls))


def request_review_and_capture(
    github: GitHubIntegration,
    writer: WriterSettings,
    draft: DraftAttempt,
    pull_request: WriterPullRequest,
    *,
    outcome: DraftOutcome,
    is_final_attempt: bool,
) -> None:
    reviews = [
        request_author_review(github, writer.docs_repository, pull_request.number, author_login)
        for author_login in source_authors_of(draft.requests)
    ]
    for review in reviews:
        if not is_final_attempt and is_transient_review_failure(review):
            raise WriterPullRequestFailed(
                f"knowledge writer could not request the author's review: {review.status_code}"
            )
    capture_draft(draft, outcome=outcome, pull_request_url=pull_request.url, reviews=reviews)
    store_pull_request(draft.task_id, draft.team_id, replace(pull_request, is_review_pending=False))


def publish_change(
    run: TaskRunDTO, team_id: int, writer: WriterSettings, *, is_final_attempt: bool
) -> PublishedPullRequest | None:
    task_id, task_run_id = run.task_id, run.id
    requests = task_requests(task_id, team_id)
    draft = DraftAttempt(requests=requests, task_id=task_id, task_run_id=task_run_id, team_id=team_id)
    docs_owner = writer.docs_repository.split("/", 1)[0]
    github = docs_github(team_id, docs_owner, priority=Priority.CRITICAL)
    if github is None:
        logger.warning("knowledge_writer_no_docs_github_integration", team_id=team_id, task_run_id=str(task_run_id))
        fail_draft(draft, "no_github_integration")
        return None
    base_sha = tasks_facade.read_task_state_entry(task_id, team_id, BASE_SHA_STATE_KEY)
    head_branch = tasks_facade.read_task_state_entry(task_id, team_id, HEAD_BRANCH_STATE_KEY)
    if not isinstance(base_sha, str) or not isinstance(head_branch, str):
        refuse_draft(draft, "base_not_recorded")
        return None
    try:
        change = read_writer_change(run, team_id)
    except WriterChangeRefused as refused:
        refuse_draft(draft, refused.reason)
        return None
    if change is None:
        fail_draft(draft, "no_writer_change")
        return None
    is_docs_feedback = has_docs_feedback(requests)
    if not change.paths and is_docs_feedback:
        capture_draft(draft, outcome="left")
        record_pull_request_failure(task_id, team_id, PAGE_LEFT_UNCHANGED)
        return None
    if not change.paths:
        refuse_draft(draft, "no_changes")
        return None
    tree = base_tree(github, writer.docs_repository, base_sha, change.paths)
    try:
        changed_files = changed_files_for(change, tree)
    except WriterChangeRefused as refused:
        refuse_draft(draft, refused.reason)
        return None
    if changed_files is None:
        refuse_draft(draft, "unsafe_base_entry")
        return None
    draft = DraftAttempt(
        requests=requests, task_id=task_id, task_run_id=task_run_id, team_id=team_id, changed_files=changed_files
    )
    docs_folders = docs_folders_for(writer, task_id, team_id)
    publication = publication_check(changed_files, docs_folders, writer.docs_repository, tree.texts, head_texts(change))
    if publication.refusal is not None:
        refuse_draft(draft, publication.refusal)
        return None
    routed_keys = routed_page_keys(task_id, team_id)
    flags = DraftFlags(
        grounding=(
            GROUNDING_NOT_RUN
            if is_docs_feedback
            else ground_draft(source_github_by_change(team_id, requests, writer.docs_repository), changed_files)
        ),
        extra_pages=extra_pages(changed_files, docs_folders, routed_keys),
        companion_flags=publication.flags,
        rules_flags=publication.rules_flags,
        unrun_enforcers=change.unrun_enforcers,
    )
    draft = replace(draft, flags=flags)
    if is_docs_feedback and (
        flags.rules_flags or changes_more_than_routed_pages(changed_files, docs_folders, routed_keys)
    ):
        refuse_draft(draft, "docs_feedback_beyond_its_page")
        return None
    store_draft_content(draft)
    team = Team.objects.get(id=team_id)
    is_opening_pull_requests = open_pull_requests_flag_state(team)
    if is_opening_pull_requests is None:
        raise WriterPullRequestFailed("knowledge writer could not read the open pull requests flag")
    if not is_opening_pull_requests:
        log_draft(draft, team, writer, OPEN_PULL_REQUESTS_OFF)
        return None
    is_author_opted_in = True if is_docs_feedback else authors_opt_in_state(source_authors_of(requests))
    if is_author_opted_in is None and not is_final_attempt:
        raise WriterPullRequestFailed("knowledge writer could not read the open pull requests authors flag")
    if not is_author_opted_in:
        log_draft(draft, team, writer, AUTHOR_NOT_OPTED_IN if is_author_opted_in is False else AUTHOR_FLAG_UNREADABLE)
        return None
    if github_app_login() is None:
        fail_draft(draft, "no_github_app_slug")
        return None
    title = change_title(requests, sorted(changed_page_keys(changed_files, docs_folders, statuses=TITLE_PAGE_STATUSES)))
    commit = build_commit(
        github,
        writer.docs_repository,
        change,
        base_sha,
        message=title,
    )
    joined = stored_joined_pull_request(task_id, team_id)
    if joined is not None:
        return publish_joined_change(github, writer, draft, joined, commit, flags, is_final_attempt=is_final_attempt)
    stacked = stored_stacked_pull_request(task_id, team_id)
    if stacked is not None and github.get_open_pull_request_for_head(writer.docs_repository, head_branch) is None:
        stack_refusal = stacked_base_refusal(github, writer.docs_repository, stacked)
        if stack_refusal is not None:
            refuse_draft(draft, stack_refusal)
            return None
    if not publish_ref(github, writer.docs_repository, head_branch, commit):
        refuse_draft(draft, "branch_moved")
        return None
    pull_request = open_pull_request(github, writer.docs_repository, requests, title, head_branch, flags, stacked)
    if isinstance(pull_request, GitHubStepFailed):
        raise reported_step_failure(pull_request, team_id, task_run_id)
    store_pull_request(task_id, team_id, replace(pull_request, is_review_pending=True))
    tasks_facade.update_task_state_entry(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, replace_entry_with(None))
    request_review_and_capture(github, writer, draft, pull_request, outcome="opened", is_final_attempt=is_final_attempt)
    logger.info(
        "knowledge_writer_pull_request_published",
        task_id=str(task_id),
        task_run_id=str(task_run_id),
        team_id=team_id,
        pull_request_number=pull_request.number,
    )
    return PublishedPullRequest(repository=writer.docs_repository, number=pull_request.number)


def publish_joined_change(
    github: GitHubIntegration,
    writer: WriterSettings,
    draft: DraftAttempt,
    joined: WriterPullRequest,
    commit: DocsCommit,
    flags: DraftFlags,
    *,
    is_final_attempt: bool,
) -> PublishedPullRequest | None:
    refusal = publish_joined_commit(github, writer, draft, joined, commit, flags)
    if refusal is not None:
        refuse_draft(draft, refusal)
        return None
    store_pull_request(draft.task_id, draft.team_id, replace(joined, is_review_pending=True))
    tasks_facade.update_task_state_entry(
        draft.task_id, draft.team_id, PULL_REQUEST_FAILURE_STATE_KEY, replace_entry_with(None)
    )
    request_review_and_capture(github, writer, draft, joined, outcome="joined", is_final_attempt=is_final_attempt)
    logger.info(
        "knowledge_writer_pull_request_joined",
        task_id=str(draft.task_id),
        task_run_id=str(draft.task_run_id),
        team_id=draft.team_id,
        pull_request_number=joined.number,
    )
    return PublishedPullRequest(repository=writer.docs_repository, number=joined.number)


def publish_joined_commit(
    github: GitHubIntegration,
    writer: WriterSettings,
    draft: DraftAttempt,
    joined: WriterPullRequest,
    commit: DocsCommit,
    flags: DraftFlags,
) -> str | None:
    if branch_holds_commit(github, writer.docs_repository, joined.head_branch, commit):
        return None
    stack_refusal = stacked_base_refusal(
        github, writer.docs_repository, stored_stacked_pull_request(draft.task_id, draft.team_id)
    )
    if stack_refusal is not None:
        return stack_refusal
    if pull_request_approvals(github, writer.docs_repository, joined.number).is_approved:
        return "joined_pull_request_approved"
    listed = read_github_json(
        github,
        f"/repos/{writer.docs_repository}/pulls/{joined.number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
    )
    if not isinstance(listed, dict) or listed.get("state") != "open":
        return "joined_pull_request_closed"
    pull_request_node_id = str(listed.get("node_id") or "")
    source_link = joined_source_link(str(listed.get("body") or ""), source_urls_of(draft.requests), flags)
    if source_link is not None and not is_body_within_limit(source_link.joined_body):
        return "joined_pull_request_body_full"
    link_joined_source(github, writer.docs_repository, joined.number, source_link)
    must_become_draft = not flags.is_ready_for_review and not listed.get("draft")
    if must_become_draft and not set_pull_request_draft(github, pull_request_node_id, is_draft=True):
        unlink_joined_source(github, writer.docs_repository, joined.number, source_link)
        raise WriterPullRequestFailed("knowledge writer could not turn a joined pull request into a draft")
    edits = JoinedEdits(
        pull_request_number=joined.number,
        pull_request_node_id=pull_request_node_id,
        source_link=source_link,
        is_newly_draft=must_become_draft,
    )
    try:
        is_published = update_ref(
            github, writer.docs_repository, listed["base"]["repo"]["node_id"], joined.head_branch, commit
        )
    except (DocsCommitFailed, *GITHUB_READ_ERRORS):
        if not branch_holds_commit(github, writer.docs_repository, joined.head_branch, commit):
            undo_joined_edits(github, writer.docs_repository, edits)
        raise
    if is_published:
        return None
    undo_joined_edits(github, writer.docs_repository, edits)
    return "branch_moved"


def undo_joined_edits(github: GitHubIntegration, docs_repository: str, edits: JoinedEdits) -> None:
    unlink_joined_source(github, docs_repository, edits.pull_request_number, edits.source_link)
    if edits.is_newly_draft:
        set_pull_request_draft(github, edits.pull_request_node_id, is_draft=False)


def link_joined_source(
    github: GitHubIntegration,
    docs_repository: str,
    pull_request_number: int,
    source_link: JoinedSourceLink | None,
) -> None:
    if source_link is None:
        return
    updated = github.update_pull_request_body(docs_repository, pull_request_number, source_link.joined_body)
    if not updated.get("success"):
        raise WriterPullRequestFailed(f"knowledge writer could not link a joined source: {updated.get('status_code')}")


def unlink_joined_source(
    github: GitHubIntegration, docs_repository: str, pull_request_number: int, source_link: JoinedSourceLink | None
) -> None:
    if source_link is None:
        return
    unlinked_body = unlinked_pull_request_body(github, docs_repository, pull_request_number, source_link)
    if unlinked_body is None:
        logger.warning("knowledge_writer_joined_source_link_kept", pull_request_number=pull_request_number)
        return
    restored = github.update_pull_request_body(docs_repository, pull_request_number, unlinked_body)
    if not restored.get("success"):
        logger.warning(
            "knowledge_writer_joined_source_link_kept",
            pull_request_number=pull_request_number,
            status_code=restored.get("status_code"),
        )


def unlinked_pull_request_body(
    github: GitHubIntegration, docs_repository: str, pull_request_number: int, source_link: JoinedSourceLink
) -> str | None:
    try:
        listed = read_pull_request(github, docs_repository, pull_request_number)
    except (WriterPullRequestFailed, *GITHUB_READ_ERRORS):
        return None
    current_body = str(listed.get("body") or "").replace("\r\n", "\n")
    if current_body.count(source_link.added_text) != 1:
        return None
    return current_body.replace(source_link.added_text, source_link.replaced_text)


def set_pull_request_draft(github: GitHubIntegration, pull_request_node_id: str, *, is_draft: bool) -> bool:
    mutation_name = "convertPullRequestToDraft" if is_draft else "markPullRequestReadyForReview"
    try:
        reply = github._gh_graphql(
            DRAFT_STATE_MUTATION.format(mutation_name=mutation_name),
            {"pullRequest": pull_request_node_id},
            endpoint=f"/graphql:{mutation_name}",
            retry_transient=False,
        )
    except GITHUB_READ_ERRORS as error:
        logger.warning("knowledge_writer_draft_state_unchanged", is_draft=is_draft, error_type=type(error).__name__)
        return False
    changed = (reply.get(mutation_name) or {}).get("pullRequest") or {}
    return changed.get("isDraft") is is_draft


def joined_source_link(body: str, source_urls: list[str], flags: DraftFlags) -> JoinedSourceLink | None:
    link_back = LINK_BACK_PATTERN.search(body)
    new_urls = unlinked_source_urls(link_back, source_urls)
    if not new_urls:
        return None
    source_link = joined_body_link(body, link_back, new_urls, joined_flag_sections(new_urls, flags))
    if is_body_within_limit(source_link.joined_body):
        return source_link
    return joined_body_link(body, link_back, new_urls, joined_flag_summary(new_urls, flags))


def has_room_to_join(body: str, source_urls: list[str]) -> bool:
    link_back = LINK_BACK_PATTERN.search(body)
    new_urls = unlinked_source_urls(link_back, source_urls)
    summary_link = joined_body_link(body, link_back, new_urls, [flag_summary_line(new_urls)])
    return not new_urls or is_body_within_limit(summary_link.joined_body)


def unlinked_source_urls(link_back: re.Match[str] | None, source_urls: list[str]) -> list[str]:
    linked_urls = linked_source_urls(link_back)
    return [source_url for source_url in source_urls if source_url not in linked_urls]


def joined_body_link(
    body: str, link_back: re.Match[str] | None, new_urls: list[str], flag_sections: list[str]
) -> JoinedSourceLink:
    linked_block = link_back_block([*linked_source_urls(link_back), *new_urls])
    added_text = "\n\n".join([*flag_sections, linked_block])
    if link_back is None:
        return JoinedSourceLink(
            joined_body=f"{body.rstrip()}\n\n{added_text}", added_text=f"\n\n{added_text}", replaced_text=""
        )
    return JoinedSourceLink(
        joined_body=f"{body[: link_back.start()].rstrip()}\n\n{added_text}{body[link_back.end() :]}",
        added_text=added_text,
        replaced_text=link_back.group(0),
    )


def linked_source_urls(link_back: re.Match[str] | None) -> list[str]:
    if link_back is None:
        return []
    return [line.removeprefix("- ") for line in link_back.group(1).splitlines() if line.startswith("- ")]


def author_opt_in_state(author_login: str | None) -> bool | None:
    if author_login is None or author_login.lower() == github_app_login():
        return False
    return open_pull_requests_author_flag_state(author_login)


def authors_opt_in_state(author_logins: list[str | None]) -> bool | None:
    states = {author_opt_in_state(author_login) for author_login in author_logins}
    if False in states:
        return False
    return None if None in states else True


@dataclass(frozen=True)
class AuthorReview:
    requested_login: str | None
    skip_reason: str | None = None
    status_code: int | None = None


def request_author_review(
    github: GitHubIntegration, docs_repository: str, pull_request_number: int, author_login: str | None
) -> AuthorReview:
    if author_login is None or author_login.lower() == github_app_login():
        return AuthorReview(requested_login=None, skip_reason=NO_HUMAN_AUTHOR)
    try:
        requested = github.request_pull_request_reviews(docs_repository, pull_request_number, [author_login])
    except Exception:
        logger.warning("knowledge_writer_review_request_raised", pull_request_number=pull_request_number, exc_info=True)
        requested = {"success": False}
    if not requested.get("success") and is_review_requested_from(
        github, docs_repository, pull_request_number, author_login
    ):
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


def is_review_requested_from(
    github: GitHubIntegration, docs_repository: str, pull_request_number: int, author_login: str
) -> bool:
    try:
        listed = github.get_pull_request(docs_repository, pull_request_number)
    except GITHUB_READ_ERRORS:
        return False
    requested_logins = {str(login).lower() for login in listed.get("requested_reviewers") or []}
    return bool(listed.get("success")) and author_login.lower() in requested_logins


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
        head_text = head_by_path.get(path) if path in change.written else ""
        status = changed_file_status(is_in_base=base_entry is not None, is_deleted=path in change.deleted)
        try:
            changed_files.append(changed_file_entry(path, status, base_text, head_text, change.patches.get(path)))
        except PatchMismatch as mismatch:
            raise WriterChangeRefused("patch_mismatch") from mismatch
    return changed_files


def is_absent_or_directory(entry: BaseEntry | None) -> bool:
    return entry is None or entry.mode == DIRECTORY_MODE


def head_texts(change: WriterChange) -> dict[str, str | None]:
    return {path: decoded_text(content) for path, content in change.written.items()}


def changes_more_than_routed_pages(
    changed_files: list[dict], docs_folders: tuple[str, ...], routed_keys: frozenset[str]
) -> bool:
    return any(
        changed_file.get("status") != "modified"
        or docs_folder_page_key(changed_file["filename"], docs_folders) not in routed_keys
        for changed_file in changed_files
    )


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
    reviews: Sequence[AuthorReview] = (),
    findings: Sequence[FindingDelivery] = (),
) -> None:
    lead = draft.requests[0]
    lead_review = reviews[0] if reviews else None
    capture_writer_event(
        DRAFT_EVENT,
        team_id=draft.team_id,
        event_key=f"draft:{draft.task_run_id}:{outcome}",
        failure_log="knowledge_writer_draft_capture_failed",
        properties={
            "dedupe_id": lead.dedupe_id,
            "source": lead.source,
            "source_url": lead.source_url,
            "source_urls": source_urls_of(draft.requests),
            "routed_page_urls": routed_page_urls_of(draft.requests),
            "task_id": str(draft.task_id),
            "outcome": outcome,
            "refusal": refusal,
            "failure": failure,
            "pull_request_url": pull_request_url,
            "review_requested": lead_review.requested_login if lead_review is not None else None,
            "review_requests": [
                {"author_login": author_login, **asdict(review)}
                for author_login, review in zip(source_authors_of(draft.requests), reviews)
            ],
            "review_request_skipped": lead_review.skip_reason if lead_review is not None else None,
            "review_request_status_code": lead_review.status_code if lead_review is not None else None,
            "findings": [asdict(finding) for finding in findings],
            **draft_content_json.dump_python(draft_content(draft), mode="json"),
            "team_id": draft.team_id,
        },
    )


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
        draft.task_id, draft.team_id, DRAFT_CONTENT_STATE_KEY, replace_entry_with(stored)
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


def docs_folders_for(writer: WriterSettings, task_id: UUID, team_id: int) -> tuple[str, ...]:
    return docs_folders_of(writer, tasks_facade.read_task_state_entry(task_id, team_id, DOCS_CONTENT_ROOT_STATE_KEY))


def publication_check(
    changed_files: list[dict],
    docs_folders: tuple[str, ...],
    docs_repository: str,
    base_texts: Mapping[str, str | None],
    head_texts: Mapping[str, str | None],
) -> CompanionCheck:
    docs_url_path = urlparse(docs_source_for(docs_repository).docs_url_prefix).path
    companion = companion_check(changed_files, docs_folders, docs_url_path, base_texts, head_texts)
    if companion.refusal is not None:
        return companion
    if not all(is_page_source_or_companion(changed_file["filename"]) for changed_file in changed_files):
        return CompanionCheck(refusal="non_page_file", flags=())
    if any(head_text is None for head_text in head_texts.values()):
        return CompanionCheck(refusal="non_text_file", flags=())
    return companion


def is_page_source_or_companion(path: str) -> bool:
    return path.endswith(DOCS_SOURCE_EXTENSIONS) or is_companion_path(path)


def routed_page_keys(task_id: UUID, team_id: int) -> frozenset[str]:
    stored = tasks_facade.read_task_state_entry(task_id, team_id, ROUTED_PAGE_KEYS_STATE_KEY)
    if not isinstance(stored, list):
        return frozenset()
    return frozenset(page_key for page_key in stored if isinstance(page_key, str))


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


def refuse_publication(task_id: UUID, team_id: int, task_run_id: UUID, reason: str) -> None:
    capture_exception(
        WriterPullRequestFailed("knowledge writer refused to publish a docs branch"),
        {"team_id": team_id, "task_run_id": str(task_run_id), "reason": reason},
    )
    record_pull_request_failure(task_id, team_id, reason)


def record_pull_request_failure(task_id: UUID, team_id: int, reason: str) -> None:
    logger.warning("knowledge_writer_pull_request_failed", task_id=str(task_id), team_id=team_id, reason=reason)
    tasks_facade.update_task_state_entry(task_id, team_id, PULL_REQUEST_FAILURE_STATE_KEY, replace_entry_with(reason))


def open_pull_request(
    github: GitHubIntegration,
    docs_repository: str,
    requests: Sequence[DocsRequest],
    title: str,
    head_branch: str,
    flags: DraftFlags,
    stacked: StackedPullRequest | None,
) -> WriterPullRequest | GitHubStepFailed:
    created = github.create_pull_request(
        docs_repository.split("/", 1)[1],
        title=title,
        body=pull_request_body(requests, flags),
        head_branch=head_branch,
        base_branch=stacked.head_branch if stacked is not None else None,
        draft=not flags.is_ready_for_review,
    )
    if created.get("success"):
        return WriterPullRequest(number=created["pr_number"], url=created["pr_url"], head_branch=head_branch)
    already_open = already_open_pull_request(github, docs_repository, head_branch, created)
    if already_open is None:
        return github_step_failed("create_pull_request", created)
    logger.info("knowledge_writer_pull_request_adopted", pull_request_number=already_open.number)
    return already_open


def already_open_pull_request(
    github: GitHubIntegration, docs_repository: str, head_branch: str, created: dict
) -> WriterPullRequest | None:
    if created.get("status_code") != 422:
        return None
    listed = github.get_open_pull_request_for_head(docs_repository, head_branch)
    if listed is None or not isinstance(listed.get("url"), str):
        return None
    return WriterPullRequest(number=listed["number"], url=listed["url"], head_branch=head_branch)


def settle_pull_request(
    team_id: int,
    repository: str,
    pull_request_number: int,
    *,
    timed_out: bool,
    held_head_branches: frozenset[str] = frozenset(),
) -> bool:
    github = docs_github(team_id, repository.split("/", 1)[0], priority=Priority.NORMAL)
    if github is None:
        raise WriterPullRequestFailed(
            "knowledge writer lost its docs GitHub integration before settling a pull request"
        )
    listed = read_github_json(
        github, f"/repos/{repository}/pulls/{pull_request_number}", endpoint="/repos/{owner}/{repo}/pulls/{pull_number}"
    )
    approvals = pull_request_approvals(github, repository, pull_request_number)
    closed = closed_pull_request(
        github,
        repository,
        listed,
        is_approved=approvals.is_approved,
        timed_out=timed_out,
        held_head_branches=held_head_branches,
    )
    if closed is None:
        return False
    pull_request_close = read_pull_request_close(github, team_id, repository, closed)
    capture_outcome(team_id, repository, closed, pull_request_close=pull_request_close, approvals=approvals)
    if pull_request_close.reason != "merged":
        delete_writer_branch(github, team_id, repository, closed)
    return True


def read_github_json(github: GitHubIntegration, path: str, *, endpoint: str, params: dict | None = None) -> object:
    response = github.api_request("GET", path, endpoint=endpoint, params=params)
    if response.status_code != 200:
        raise WriterPullRequestFailed(f"knowledge writer could not read {endpoint}: {response.status_code}")
    return response.json()


def read_pull_request(github: GitHubIntegration, repository: str, pull_request_number: int) -> dict:
    listed = read_github_json(
        github,
        f"/repos/{repository}/pulls/{pull_request_number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
    )
    if not isinstance(listed, dict):
        raise WriterPullRequestFailed("knowledge writer read a pull request that is not an object")
    return listed


@frozen
class PullRequestApprovals:
    approval_times: tuple[datetime, ...]
    is_truncated: bool

    @property
    def is_approved(self) -> bool:
        return bool(self.approval_times) or self.is_truncated


def pull_request_approvals(
    github: GitHubIntegration, repository: str, pull_request_number: int
) -> PullRequestApprovals:
    approval_times: list[datetime] = []
    for page in range(1, MAX_REVIEW_PAGES + 1):
        reviews = pull_request_review_page(github, repository, pull_request_number, page)
        approval_times.extend(
            github_time(review["submitted_at"])
            for review in reviews
            if review.get("state") == "APPROVED"
            and review.get("submitted_at")
            and review.get("author_association") in MAINTAINER_ASSOCIATIONS
        )
        if len(reviews) < REVIEWS_PER_PAGE:
            return PullRequestApprovals(approval_times=tuple(approval_times), is_truncated=False)
    unread_reviews = pull_request_review_page(github, repository, pull_request_number, MAX_REVIEW_PAGES + 1)
    return PullRequestApprovals(approval_times=tuple(approval_times), is_truncated=bool(unread_reviews))


def pull_request_review_page(
    github: GitHubIntegration, repository: str, pull_request_number: int, page: int
) -> list[dict]:
    reviews = read_github_json(
        github,
        f"/repos/{repository}/pulls/{pull_request_number}/reviews",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/reviews",
        params={"per_page": REVIEWS_PER_PAGE, "page": page},
    )
    if not isinstance(reviews, list):
        raise WriterPullRequestFailed("knowledge writer read pull request reviews that are not a list")
    return reviews


def closed_pull_request(
    github: GitHubIntegration,
    repository: str,
    listed: object,
    *,
    is_approved: bool,
    timed_out: bool,
    held_head_branches: frozenset[str],
) -> dict | None:
    if not isinstance(listed, dict):
        raise WriterPullRequestFailed("knowledge writer read a pull request that is not an object")
    if listed.get("state") == "closed":
        return listed
    if not timed_out or is_approved or listed["head"]["ref"] in held_head_branches:
        return None
    if not is_head_stale(github, repository, listed):
        return None
    return close_pull_request(github, repository, listed["number"])


def close_pull_request(github: GitHubIntegration, repository: str, pull_request_number: int) -> dict:
    closed = github.api_request(
        "PATCH",
        f"/repos/{repository}/pulls/{pull_request_number}",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}",
        json_body={"state": "closed"},
    )
    if closed.status_code != 200:
        raise WriterPullRequestFailed(f"knowledge writer could not close a pull request: {closed.status_code}")
    return closed.json()


def is_head_stale(github: GitHubIntegration, repository: str, listed: dict) -> bool:
    head_commit = read_github_json(
        github,
        f"/repos/{repository}/git/commits/{listed['head']['sha']}",
        endpoint="/repos/{owner}/{repo}/git/commits/{commit_sha}",
    )
    if not isinstance(head_commit, dict):
        raise WriterPullRequestFailed("knowledge writer read a head commit that is not an object")
    return timezone.now() - github_time(head_commit["committer"]["date"]) >= STALE_AFTER


def is_closed_to_rerun(team_id: int, repository: str, pull_request_number: int) -> bool:
    user_id = configured_writer_user_id()
    return user_id is not None and bool(
        tasks_facade.owner_origin_task_ids_with_state_entry(
            team_id=team_id,
            created_by_id=user_id,
            origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
            key=closed_to_rerun_state_key(repository, pull_request_number),
        )
    )


@frozen
class PullRequestClose:
    reason: CloseReason
    closed_by: str | None
    commits_by_others: int | None


def read_pull_request_close(github: GitHubIntegration, team_id: int, repository: str, closed: dict) -> PullRequestClose:
    if closed.get("merged") is True or closed.get("merged_at"):
        return PullRequestClose(
            reason="merged",
            closed_by=login_of(closed.get("merged_by")),
            commits_by_others=count_commits_by_others(github, repository, closed["number"]),
        )
    issue = read_github_json(
        github,
        f"/repos/{repository}/issues/{closed['number']}",
        endpoint="/repos/{owner}/{repo}/issues/{issue_number}",
    )
    closed_by = login_of((issue if isinstance(issue, dict) else {}).get("closed_by"))
    return PullRequestClose(
        reason=unmerged_close_reason(team_id, repository, closed["number"], closed_by),
        closed_by=closed_by,
        commits_by_others=None,
    )


def unmerged_close_reason(
    team_id: int, repository: str, pull_request_number: int, closed_by: str | None
) -> CloseReason:
    app_login = github_app_login()
    if app_login is None or closed_by != app_login:
        return "closed_by_reviewer"
    return "closed_to_rerun" if is_closed_to_rerun(team_id, repository, pull_request_number) else "closed_stale"


def login_of(account: object) -> str | None:
    login = (account if isinstance(account, dict) else {}).get("login")
    return str(login).lower() if login else None


def count_commits_by_others(github: GitHubIntegration, repository: str, pull_request_number: int) -> int:
    commits = read_github_json(
        github,
        f"/repos/{repository}/pulls/{pull_request_number}/commits",
        endpoint="/repos/{owner}/{repo}/pulls/{pull_number}/commits",
        params={"per_page": COMMITS_PER_PAGE},
    )
    if not isinstance(commits, list):
        raise WriterPullRequestFailed("knowledge writer read pull request commits that are not a list")
    app_login = github_app_login()
    return sum(1 for commit in commits if login_of(commit.get("author")) != app_login)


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
    team_id: int,
    repository: str,
    closed: dict,
    *,
    pull_request_close: PullRequestClose,
    approvals: PullRequestApprovals,
) -> None:
    opened_at = github_time(closed["created_at"])
    first_approval_at = min(approvals.approval_times, default=None)
    send_writer_event(
        OUTCOME_EVENT,
        team_id=team_id,
        event_key=f"outcome:{repository.lower()}#{closed['number']}",
        raise_on_error=True,
        properties={
            "pull_request_url": closed.get("html_url"),
            "merged": pull_request_close.reason == "merged",
            "approved": approvals.is_approved,
            "hours_to_first_approval": hours_between(opened_at, first_approval_at)
            if first_approval_at is not None
            else None,
            "hours_open": hours_between(opened_at, github_time(closed["closed_at"])),
            "close_reason": pull_request_close.reason,
            "closed_by": pull_request_close.closed_by,
            "commits_by_others": pull_request_close.commits_by_others,
        },
    )


def github_time(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp)


def hours_between(start: datetime, end: datetime) -> float:
    return round((end - start).total_seconds() / SECONDS_PER_HOUR, 2)
