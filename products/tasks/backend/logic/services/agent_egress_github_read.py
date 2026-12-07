import ssl
import math
import asyncio
from datetime import date
from functools import partial
from typing import Literal, Self
from urllib.parse import urlparse
from uuid import UUID

from django.db import transaction
from django.utils import timezone

import orjson
import aiohttp
import requests
from asgiref.sync import async_to_sync
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from posthog.egress.github.limiter import (
    classify_github_resource,
    github_agent_read_key,
    persist_observed_core_limit,
    remember_observed_core_limit,
)
from posthog.egress.github.transport import (
    GitHubEgressBudgetExhausted,
    GitHubRateLimitError,
    async_github_request,
    github_api_path,
    raise_if_github_rate_limited,
)
from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.async_client import (
    EnvironmentProxyRequest,
    NoDecompressionConnector,
    SharedDNSResolver,
    environment_ssl_context,
    run_sync_egress,
    sync_egress_team,
)
from posthog.egress.transport.transport import EgressRedirectRefused

from products.tasks.backend.logic.services.agent_egress import _run_actor_matches
from products.tasks.backend.logic.services.agent_egress_git import GitReadCredential
from products.tasks.backend.logic.services.agent_egress_github import (
    AgentEgressGitHubGrants,
    GitHubApiReadCredential,
    GitHubReadOperation,
    github_api_read_access,
)
from products.tasks.backend.models import AgentEgressRegistration, Task, TaskRun

MAX_GITHUB_RESPONSE_BYTES = 2 * 1024 * 1024
GITHUB_READ_DEADLINE_SECONDS = 10

_RESULT_FIELDS = frozenset(
    "id node_id number url html_url repository_url title body state locked draft merged mergeable "
    "mergeable_state merged_at created_at updated_at closed_at diff_url patch_url issue_url commits_url "
    "review_comments_url review_comment_url comments_url statuses_url author_association merge_commit_sha "
    "commits additions deletions changed_files comments review_comments maintainer_can_modify "
    "filename previous_filename sha status changes patch raw_url blob_url contents_url "
    "submitted_at commit_id pull_request_url".split()
)
_USER_FIELDS = frozenset("id login node_id type html_url avatar_url".split())
_REPO_FIELDS = frozenset("id node_id name full_name private html_url".split())


def _scalar_fields(value: dict, fields: frozenset[str]) -> dict[str, JsonValue]:
    return {
        key: item
        for key, item in value.items()
        if key in fields and (item is None or type(item) in (str, int, float, bool))
    }


def _project_item(item: dict) -> dict[str, JsonValue]:
    result = _scalar_fields(item, _RESULT_FIELDS)
    for key in ("user", "assignee", "merged_by"):
        value = item.get(key)
        if isinstance(value, dict):
            result[key] = _scalar_fields(value, _USER_FIELDS)
    for key in ("head", "base"):
        value = item.get(key)
        if isinstance(value, dict):
            branch: dict[str, JsonValue] = _scalar_fields(value, frozenset(("label", "ref", "sha")))
            if isinstance(value.get("repo"), dict):
                branch["repo"] = _scalar_fields(value["repo"], _REPO_FIELDS)
            result[key] = branch
    pull = item.get("pull_request")
    if isinstance(pull, dict):
        result["pull_request"] = _scalar_fields(
            pull, frozenset(("url", "html_url", "diff_url", "patch_url", "merged_at"))
        )
    for key, fields in (
        ("labels", frozenset(("id", "name", "description", "color"))),
        ("assignees", _USER_FIELDS),
        ("requested_reviewers", _USER_FIELDS),
    ):
        value = item.get(key)
        if isinstance(value, list):
            result[key] = [_scalar_fields(entry, fields) for entry in value if isinstance(entry, dict)]
    return result


class GitHubReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    operation: GitHubReadOperation
    repository: str
    pull_number: int | None = Field(default=None, strict=True, gt=0, lt=2**31)
    page: int = Field(default=1, strict=True, ge=1, le=100)
    per_page: int = Field(default=30, strict=True, ge=1, le=100)
    state: Literal["open", "closed", "all"] = "all"
    title: str = Field(default="", max_length=128, pattern=r"^[a-zA-Z0-9 _.-]*$")
    merged_after: date | None = None
    merged_before: date | None = None

    @field_validator("repository")
    @classmethod
    def validate_repository(cls, value: str) -> str:
        return GitReadCredential.validate_repository(value)

    @model_validator(mode="after")
    def validate_operation(self) -> Self:
        allowed = {"operation", "repository"}
        match self.operation:
            case GitHubReadOperation.PULL_REQUEST_SEARCH:
                allowed |= {"title", "merged_after", "merged_before", "page", "per_page"}
                if self.merged_after is None or self.merged_before is None or self.merged_after > self.merged_before:
                    raise ValueError("Search requires an ordered merge date range")
            case GitHubReadOperation.PULL_REQUEST_LIST:
                allowed |= {"state", "page", "per_page"}
            case _:
                allowed.add("pull_number")
                if self.pull_number is None:
                    raise ValueError("Pull request number is required")
                if self.operation != GitHubReadOperation.PULL_REQUEST_GET:
                    allowed |= {"page", "per_page"}
        if (self.page - 1) * self.per_page >= self.result_limit():
            raise ValueError("Page exceeds the result limit")
        if self.model_fields_set - allowed:
            raise ValueError("Parameters do not match the operation")
        return self

    def result_limit(self) -> int:
        return {
            GitHubReadOperation.PULL_REQUEST_SEARCH: 1000,
            GitHubReadOperation.PULL_REQUEST_FILES: 3000,
        }.get(self.operation, 10000)

    def path(self) -> str:
        root = f"/repos/{self.repository}/pulls"
        match self.operation:
            case GitHubReadOperation.PULL_REQUEST_SEARCH:
                return "/search/issues"
            case GitHubReadOperation.PULL_REQUEST_LIST:
                return root
            case GitHubReadOperation.PULL_REQUEST_GET:
                return f"{root}/{self.pull_number}"
            case GitHubReadOperation.PULL_REQUEST_FILES:
                return f"{root}/{self.pull_number}/files"
            case GitHubReadOperation.PULL_REQUEST_REVIEWS:
                return f"{root}/{self.pull_number}/reviews"

    def params(self) -> dict[str, str | int]:
        if self.operation == GitHubReadOperation.PULL_REQUEST_GET:
            return {}
        params: dict[str, str | int] = {"page": self.page, "per_page": self.per_page}
        if self.operation == GitHubReadOperation.PULL_REQUEST_LIST:
            params.update(state=self.state, sort="updated", direction="desc")
        elif self.operation == GitHubReadOperation.PULL_REQUEST_SEARCH:
            query = f"repo:{self.repository} is:pr merged:{self.merged_after}..{self.merged_before}"
            if self.title:
                query += f' "{self.title}" in:title'
            params.update(q=query, sort="updated", order="desc")
        return params


class GitHubReadResult(BaseModel):
    repository: str
    operation: GitHubReadOperation
    credential_version: UUID
    items: list[dict[str, JsonValue]]
    next_page: int | None
    incomplete: bool


class GitHubReadError(Exception):
    def __init__(self, code: str, status: int, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


async def _read_response(response: aiohttp.ClientResponse) -> bytes:
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        body.extend(chunk)
        if len(body) > MAX_GITHUB_RESPONSE_BYTES:
            raise GitHubReadError("github_response_too_large", 502)
    return bytes(body)


def _payload_api_path(value: object) -> str | None:
    """The lowercased API path of a URL in a GitHub payload, or None when it is not a plain URL on the
    GitHub API host. An identity URL carries no query, path parameters or fragment, and urlparse would
    drop the last two, so a URL with any of them is refused rather than compared without them."""
    url = str(value)
    parsed = urlparse(url)
    if parsed.query or parsed.params or parsed.fragment:
        return None
    try:
        return github_api_path(url).lower()
    except ValueError:
        return None


async def _request_github(
    request: GitHubReadRequest,
    credential: GitHubApiReadCredential,
    response: requests.Response,
    ssl_context: ssl.SSLContext | None,
) -> None:
    timeout = aiohttp.ClientTimeout(total=None, connect=3, sock_read=3, ceil_threshold=math.inf)
    async with (
        asyncio.timeout(GITHUB_READ_DEADLINE_SECONDS),
        aiohttp.ClientSession(
            timeout=timeout,
            trust_env=False,
            request_class=EnvironmentProxyRequest,
            auto_decompress=False,
            connector=NoDecompressionConnector(ssl=ssl_context or True, resolver=SharedDNSResolver()),
        ) as session,
    ):
        session._retry_connection = False
        await run_sync_egress(partial(_admit_agent_read, request, credential))
        try:
            upstream = await async_github_request(
                session,
                "GET",
                request.path(),
                source="agent_egress_github",
                priority=Priority.BATCH,
                installation_id=str(credential.installation_id),
                headers={
                    "Authorization": f"Bearer {credential.token.get_secret_value()}",
                    "Accept-Encoding": "identity",
                },
                params=request.params(),
                allow_redirects=False,
            )
        except EgressRedirectRefused:
            raise GitHubReadError("github_upstream_error", 502) from None
        async with upstream:
            response.status_code = upstream.status
            response.headers.update(upstream.headers)
            if remember_observed_core_limit(str(credential.installation_id), response, persist=False):
                await run_sync_egress(
                    partial(persist_observed_core_limit, str(credential.installation_id), socket_timeout=0.2),
                    write_key=str(credential.installation_id),
                )
            raise_if_github_rate_limited(response)
            if upstream.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
                raise GitHubReadError("github_invalid_response", 502)
            response._content = await _read_response(upstream)


def _result_items(body: object, request: GitHubReadRequest, repository_id: int) -> list[dict[str, JsonValue]]:
    raw = [body] if request.operation == GitHubReadOperation.PULL_REQUEST_GET else body
    if not isinstance(raw, list) or len(raw) > request.per_page:
        raise GitHubReadError("github_invalid_response", 502)
    root = f"/repos/{request.repository}"
    for item in raw:
        if not isinstance(item, dict):
            raise GitHubReadError("github_invalid_response", 502)
        number = item.get("number")
        base = item.get("base")
        repository = base.get("repo") if isinstance(base, dict) else None
        if not (
            type(number) is int
            and number > 0
            and _payload_api_path(item.get("url")) == f"{root}/pulls/{number}"
            and (request.pull_number is None or number == request.pull_number)
            and isinstance(repository, dict)
            and type(repository.get("id")) is int
            and repository["id"] == repository_id
            and str(repository.get("full_name", "")).lower() == request.repository
        ):
            raise GitHubReadError("github_repository_mismatch", 502)
    return [_project_item(item) for item in raw]


def _admit_agent_read(request: GitHubReadRequest, credential: GitHubApiReadCredential) -> None:
    path = request.path()
    limiter = get_outbound_rate_limiter()
    key = github_agent_read_key(credential.installation_id, resource=classify_github_resource(path))
    if not limiter.consume_sync(key, priority=Priority.BATCH, source="agent_egress_github"):
        wait = max(
            limiter.pace_seconds(key, priority=Priority.BATCH),
            limiter.admission_interval_seconds(key, priority=Priority.BATCH),
        )
        raise GitHubReadError("github_agent_budget_exhausted", 429, max(1, math.ceil(wait)))


def _fetch_github(request: GitHubReadRequest, credential: GitHubApiReadCredential) -> object:
    response = requests.Response()
    response.status_code = 0
    response._content = b""
    try:
        async_to_sync(_request_github)(request, credential, response, environment_ssl_context())
        raise_if_github_rate_limited(response)
        if response.status_code != 200:
            raise GitHubReadError("github_upstream_error", 502)
        try:
            body = orjson.loads(response.content)
        except orjson.JSONDecodeError:
            raise GitHubReadError("github_invalid_response", 502) from None
    except GitHubEgressBudgetExhausted:
        raise GitHubReadError("github_budget_exhausted", 429, 60) from None
    except GitHubRateLimitError as error:
        raise GitHubReadError("github_rate_limited", 429, max(1, error.retry_after or 60)) from None
    except TimeoutError:
        raise GitHubReadError("github_timeout", 504) from None
    except aiohttp.ClientError:
        raise GitHubReadError("github_unavailable", 503) from None
    return body


def execute_github_read(
    *, team_id: int, run_id: UUID, execution_id: UUID, region: str, request: GitHubReadRequest
) -> GitHubReadResult:
    if request.operation not in (GitHubReadOperation.PULL_REQUEST_GET, GitHubReadOperation.PULL_REQUEST_LIST):
        raise GitHubReadError("github_operation_unavailable", 400)
    grants = AgentEgressGitHubGrants(region=region)
    grant = grants.lookup(
        team_id=team_id,
        run_id=run_id,
        execution_id=execution_id,
        repository=request.repository,
        operation=request.operation,
    )
    if grant is None:
        raise GitHubReadError("github_grant_not_found", 404)
    registration, credential = grant
    version = registration.github_api_read_grant_version
    if version is None:
        raise GitHubReadError("github_grant_unavailable", 503)
    with sync_egress_team(team_id):
        body = _fetch_github(request, credential)
    items = _result_items(body, request, credential.repository_id)
    limit = request.result_limit()
    full_page = request.operation != GitHubReadOperation.PULL_REQUEST_GET and len(items) == request.per_page
    at_limit = request.page * request.per_page >= limit or request.page >= 100
    remaining = limit - (request.page - 1) * request.per_page
    incomplete = len(items) >= remaining or (full_page and request.page >= 100)
    result = GitHubReadResult(
        repository=request.repository,
        operation=request.operation,
        credential_version=version,
        items=items[:remaining],
        next_page=request.page + 1 if full_page and not at_limit else None,
        incomplete=incomplete,
    )
    with transaction.atomic():
        task = Task.objects.select_for_update().filter(id=registration.task_run.task_id, team_id=team_id).first()
        run = (
            TaskRun.objects.select_for_update().filter(id=run_id, team_id=team_id, task_id=task.id).first()
            if task is not None
            else None
        )
        if run is not None and task is not None:
            run.task = task
        current = grants.lookup(
            team_id=team_id,
            run_id=run_id,
            execution_id=execution_id,
            repository=request.repository,
            operation=request.operation,
        )
        if (
            current is None
            or current[0].github_api_read_grant_version != version
            or run is None
            or task is None
            or task.deleted
            or not _run_actor_matches(run, current[0].actor_id)
            or not github_api_read_access(run).allows(current[1])
            or run.is_terminal
            or (run.state or {}).get("cancel_requested_at")
        ):
            raise GitHubReadError("github_grant_changed", 404)
        lease_expires_at = (
            AgentEgressRegistration.objects.for_team(team_id)
            .filter(
                id=current[0].id,
                revoked=False,
                github_api_read_grant_version=version,
            )
            .values_list("lease_expires_at", flat=True)
            .first()
        )
        if lease_expires_at is None or min(current[1].expires_at, lease_expires_at) <= timezone.now():
            raise GitHubReadError("github_grant_changed", 404)
        return result
