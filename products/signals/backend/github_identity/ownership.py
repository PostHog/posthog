"""Resolve a sample of repository ownership before asking the identity matcher for suggestions."""

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from time import monotonic
from typing import Literal, TypedDict

from billiard.exceptions import SoftTimeLimitExceeded
from owners_yaml.codeowners import GITHUB_OWNER_HANDLE, owner_handle

from posthog.egress.limiter.policies import Priority
from posthog.models.github_integration_base import _is_safe_github_repo_path
from posthog.models.integration import GitHubIntegration
from posthog.models.integration.github import _is_safe_github_sha
from posthog.ownership.codeowners import codeowners_for_paths
from posthog.ownership.github_files import AuthenticatedRepoFiles, GitHubFilesFetcher
from posthog.ownership.paths import resolve_path_owners
from posthog.ownership.repo_files import capped_text

logger = logging.getLogger(__name__)

MAX_OWNERSHIP_REPOSITORIES = 3
_MAX_PATHS = 12
_MAX_OWNERS = 8
_MAX_COMMIT_BYTES = 4 * 1024 * 1024
_EXCLUDED_PARTS = {"", ".", "..", ".git", "node_modules", "vendor"}


class RepositoryOwnershipEvidence(TypedDict):
    repository: str
    revision: str
    path: str
    source: Literal["owners.yaml", "CODEOWNERS"]
    owners: list[str]


def _eligible_path(path: str) -> bool:
    parts = path.split("/")
    return (
        len(path) <= 256
        and len(parts) <= 7
        and path.isprintable()
        and "\\" not in path
        and _EXCLUDED_PARTS.isdisjoint(parts)
        and parts[-1] not in {"CODEOWNERS", "owners.yaml", "product.yaml"}
    )


def _repository_paths(github: GitHubIntegration, repository: str, revision: str) -> list[str]:
    deadline = monotonic() + 10
    with github.api_request(
        "GET",
        f"/repos/{repository}/commits/{revision}",
        endpoint="/repos/{owner}/{repo}/commits/{sha}",
        params={"per_page": _MAX_PATHS},
        priority=Priority.BATCH,
        stream=True,
    ) as response:
        response.raise_for_status()
        commit = json.loads(
            capped_text(response, description="repository commit", limit=_MAX_COMMIT_BYTES, deadline=deadline)
        )
    paths = {
        file["filename"]
        for file in commit.get("files", [])
        if file.get("status") in {"added", "modified", "renamed", "copied", "changed", "unchanged"}
        and _eligible_path(file["filename"])
    }
    return sorted(paths)[:_MAX_PATHS]


def _rows(
    repository: str,
    revision: str,
    source: Literal["owners.yaml", "CODEOWNERS"],
    owners_by_path: Mapping[str, Iterable[str]],
) -> list[RepositoryOwnershipEvidence]:
    result: list[RepositoryOwnershipEvidence] = []
    for path, owners in owners_by_path.items():
        handles = dict.fromkeys(
            owner.lower() for owner in owners if len(owner) <= 140 and GITHUB_OWNER_HANDLE.fullmatch(owner)
        )
        if handles:
            result.append(
                RepositoryOwnershipEvidence(
                    repository=repository,
                    revision=revision,
                    path=path,
                    source=source,
                    owners=list(handles)[:_MAX_OWNERS],
                )
            )
    return result


def _repository_evidence(
    github: GitHubIntegration, fetcher: GitHubFilesFetcher, repository: str
) -> list[RepositoryOwnershipEvidence]:
    files = AuthenticatedRepoFiles(repository, fetcher)
    revision = files.head_sha
    if not revision or not _is_safe_github_sha(revision):
        return []
    paths = _repository_paths(github, repository, revision)
    if not paths:
        return []
    codeowners = codeowners_for_paths(github, repository, paths, ref=revision)
    rows = _rows(repository, revision, "CODEOWNERS", codeowners)
    try:
        ownership = resolve_path_owners(repository, paths, files=files)
        org = ownership.github_org or repository.split("/", 1)[0]
        owners = {
            path: [owner_handle(owner, org) for owner in group] for path, group in ownership.owners_by_path.items()
        }
        rows.extend(_rows(repository, revision, "owners.yaml", owners))
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        logger.exception("Could not resolve owners.yaml for %s", repository)
    return rows


def resolve_repository_ownership_evidence(
    github: GitHubIntegration, repositories: Sequence[str]
) -> list[RepositoryOwnershipEvidence]:
    """Return bounded, commit-pinned facts from repositories selected for this installation."""
    evidence: list[RepositoryOwnershipEvidence] = []
    selected = dict.fromkeys(repo for repo in repositories if _is_safe_github_repo_path(repo))
    if not selected:
        return evidence
    fetcher = GitHubFilesFetcher.from_integration(github, priority=Priority.BATCH)
    for repository in list(selected)[:MAX_OWNERSHIP_REPOSITORIES]:
        try:
            evidence.extend(_repository_evidence(github, fetcher, repository))
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception("Could not resolve repository ownership for %s", repository)
    return evidence
