"""GitHub GraphQL and Git Data operations for per-product facts registers (zero git subprocesses)."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import NamedTuple

from posthog.models.integration import GitHubIntegration

from .product_scope import RegisteredProduct
from .records import WriterPullRequest
from .writer_change import WriterChange

MAX_SOURCE_FILE_BYTES = 2 * 1024 * 1024
FactsMaterializeFn = Callable[[GitHubIntegration, str, str, str], AbstractContextManager[tuple[Path, dict[str, bytes]]]]
FactsPublishBranchFn = Callable[[GitHubIntegration, str, str, str, str, WriterChange, str, str, str], WriterPullRequest]


def resolve_facts_branch_head(github: GitHubIntegration, facts_repository: str, facts_branch: str) -> str:
    raise NotImplementedError


def list_tree_directories(
    github: GitHubIntegration, repository: str, commit_sha: str, directories: Sequence[str]
) -> dict[str, list[tuple[str, int]]]:
    raise NotImplementedError


def _build_remote_products(
    outline_slugs: Sequence[str],
    tool_texts: Mapping[str, str | None],
    pub_scopes: Mapping[str, Mapping[str, tuple[str, ...]]],
) -> tuple[RegisteredProduct, ...]:
    raise NotImplementedError


class RemoteProductScopes(NamedTuple):
    facts_base_sha: str
    repo_key: str
    products: tuple[RegisteredProduct, ...]


def load_remote_product_scopes(
    github: GitHubIntegration, facts_repository: str, facts_branch: str, *, source_repository: str | None = None
) -> RemoteProductScopes:
    raise NotImplementedError


def _product_file_paths(
    github: GitHubIntegration, facts_repository: str, facts_base_sha: str, product_slug: str, *, include_codes: bool
) -> frozenset[str]:
    raise NotImplementedError


@contextmanager
def materialize_product_workspace(
    github: GitHubIntegration,
    facts_repository: str,
    facts_base_sha: str,
    product_slug: str,
    *,
    include_codes: bool = False,
) -> Iterator[tuple[Path, dict[str, bytes]]]:
    raise NotImplementedError


def snapshot_facts_files(repo_dir: Path) -> dict[str, bytes]:
    raise NotImplementedError


def diff_facts_files(repo_dir: Path, before_files: Mapping[str, bytes]) -> WriterChange | None:
    raise NotImplementedError


def read_source_files_at_commit(
    github: GitHubIntegration,
    repository: str,
    commit_sha: str,
    paths: Sequence[str],
    *,
    max_text_bytes: int = MAX_SOURCE_FILE_BYTES,
) -> dict[str, str]:
    raise NotImplementedError


def publish_facts_branch_pull_request(
    github: GitHubIntegration,
    facts_repository: str,
    base_branch: str,
    base_sha: str,
    head_branch: str,
    change: WriterChange,
    commit_message: str,
    pr_title: str,
    pr_body: str,
    *,
    draft: bool = False,
) -> WriterPullRequest:
    raise NotImplementedError


def delete_stale_facts_branch(github: GitHubIntegration, facts_repository: str, head_branch: str | None) -> None:
    raise NotImplementedError
