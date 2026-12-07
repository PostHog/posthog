"""GitHub GraphQL and Git Data operations for per-product facts registers (zero git subprocesses)."""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import structlog

from posthog.models.integration import GitHubIntegration

from . import facts_limits
from .github_prs import GITHUB_READ_ERRORS, GitHubStepFailed, WriterPullRequestFailed, open_or_adopt_repo_pr
from .product_scope import (
    RegisteredProduct,
    parse_public_tools_scopes,
    parse_registered_product,
    parse_repos_map,
    resolve_repo_key_from_map,
)
from .records import WriterPullRequest
from .server_commit import (
    BASE_TREE_BATCH_PATHS,
    COMMIT_TIMEOUT_SECONDS,
    DIRECTORY_MODE,
    DocsCommit,
    DocsCommitFailed,
    advance_branch_ref,
    base_tree,
    base_tree_objects,
    base_tree_query,
    build_commit,
    docs_branch_head,
    publish_ref,
)
from .writer_change import WriterChange, is_unsafe_path

logger = structlog.get_logger(__name__)

MAX_SOURCE_FILE_BYTES = facts_limits.MAX_SOURCE_FILE_BYTES

FactsMaterializeFn = Callable[
    [GitHubIntegration, str, str, str],
    AbstractContextManager[tuple[Path, dict[str, bytes]]],
]
FactsPublishBranchFn = Callable[
    [GitHubIntegration, str, str, str, str, WriterChange, str, str, str],
    WriterPullRequest,
]


def resolve_facts_branch_head(github: GitHubIntegration, facts_repository: str, facts_branch: str) -> str:
    sha = docs_branch_head(github, facts_repository, branch=facts_branch)
    if sha is None:
        raise DocsCommitFailed(f"knowledge writer could not resolve {facts_repository}@{facts_branch}")
    return sha


def list_tree_directories(
    github: GitHubIntegration,
    repository: str,
    commit_sha: str,
    directories: Sequence[str],
) -> dict[str, list[tuple[str, int]]]:
    clean_dirs = list(dict.fromkeys(d.strip("/") for d in directories if d.strip("/")))
    if not clean_dirs:
        return {}
    owner, name = repository.split("/", 1)
    listed: dict[str, list[tuple[str, int]]] = {}
    for start in range(0, len(clean_dirs), BASE_TREE_BATCH_PATHS):
        chunk = clean_dirs[start : start + BASE_TREE_BATCH_PATHS]
        aliases = [f"d{idx}" for idx in range(len(chunk))]
        variables = {
            "owner": owner,
            "name": name,
            **{f"d{idx}": f"{commit_sha}:{directory}" for idx, directory in enumerate(chunk)},
        }
        repo_obj = base_tree_objects(github, base_tree_query(aliases), variables)
        for idx, directory in enumerate(chunk):
            raw_entries = (repo_obj.get(f"d{idx}") or {}).get("entries") or []
            listed[directory] = [
                (str(entry["name"]), int(entry["mode"]))
                for entry in raw_entries
                if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry.get("mode") is not None
            ]
    return listed


def _build_remote_products(
    outline_slugs: Sequence[str],
    tool_texts: Mapping[str, str | None],
    pub_scopes: Mapping[str, Mapping[str, tuple[str, ...]]],
) -> tuple[RegisteredProduct, ...]:
    products: list[RegisteredProduct] = []
    for slug in outline_slugs:
        raw_tool = tool_texts.get(f"facts/outline/{slug}/tool.yml")
        if not raw_tool:
            continue
        try:
            parsed = parse_registered_product(slug, raw_tool)
        except (ValueError, UnicodeDecodeError):
            logger.warning("knowledge_writer_invalid_product_tool_yml", product=slug, exc_info=True)
            continue
        if not parsed.repo_prefixes and slug in pub_scopes:
            parsed = replace(parsed, repo_prefixes=pub_scopes[slug])
        products.append(parsed)
    return tuple(products)


class RemoteProductScopes(NamedTuple):
    facts_base_sha: str
    repo_key: str
    products: tuple[RegisteredProduct, ...]


def load_remote_product_scopes(
    github: GitHubIntegration,
    facts_repository: str,
    facts_branch: str,
    *,
    source_repository: str | None = None,
) -> RemoteProductScopes:
    facts_base_sha = resolve_facts_branch_head(github, facts_repository, facts_branch)
    root_tree = base_tree(
        github,
        facts_repository,
        facts_base_sha,
        frozenset({"facts/repos.yml", "facts/public-tools.yml"}),
        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
    )
    dir_entries = list_tree_directories(github, facts_repository, facts_base_sha, ("facts/outline",))
    outline_slugs = sorted(
        name for name, mode in dir_entries.get("facts/outline", ()) if mode == DIRECTORY_MODE and "/" not in name
    )

    repos_map = parse_repos_map(root_tree.texts.get("facts/repos.yml") or "")
    repo_key = resolve_repo_key_from_map(repos_map, source_repository) if source_repository else "posthog"
    if not outline_slugs:
        return RemoteProductScopes(facts_base_sha=facts_base_sha, repo_key=repo_key, products=())

    primary_keys = [k for k in repos_map if not k.endswith("com") and k != "docs"]
    if source_repository:
        primary_keys.extend([repo_key, source_repository])
    raw_public_tools = root_tree.texts.get("facts/public-tools.yml") or ""
    pub_scopes = parse_public_tools_scopes(raw_public_tools, primary_keys or ("posthog",)) if raw_public_tools else {}

    tool_paths = frozenset(f"facts/outline/{slug}/tool.yml" for slug in outline_slugs)
    tool_tree = base_tree(
        github,
        facts_repository,
        facts_base_sha,
        tool_paths,
        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
    )
    return RemoteProductScopes(
        facts_base_sha=facts_base_sha,
        repo_key=repo_key,
        products=_build_remote_products(outline_slugs, tool_tree.texts, pub_scopes),
    )


def _collect_listed_product_files(
    paths: set[str],
    slug: str,
    listed: Mapping[str, Sequence[tuple[str, int]]],
) -> None:
    outline_dir = f"facts/outline/{slug}"
    shards_dir = f"facts/facts/{slug}"
    for name, mode in listed.get(outline_dir, ()):
        if mode != DIRECTORY_MODE and name.endswith(".yml"):
            paths.add(f"{outline_dir}/{name}")
    for name, mode in listed.get(shards_dir, ()):
        if mode != DIRECTORY_MODE and name.endswith(".jsonl"):
            paths.add(f"{shards_dir}/{name}")


def _cross_product_file_paths(
    github: GitHubIntegration,
    facts_repository: str,
    facts_base_sha: str,
    product_slug: str,
    *,
    include_codes: bool,
) -> frozenset[str]:
    top = list_tree_directories(
        github,
        facts_repository,
        facts_base_sha,
        ("facts/outline", "facts/facts", "facts/data"),
    )
    slugs = sorted(
        {product_slug}
        | {name for name, mode in top.get("facts/outline", ()) if mode == DIRECTORY_MODE and "/" not in name}
        | {name for name, mode in top.get("facts/facts", ()) if mode == DIRECTORY_MODE and "/" not in name}
    )
    sub_dirs = [d for s in slugs for d in (f"facts/outline/{s}", f"facts/facts/{s}")]
    listed = list_tree_directories(github, facts_repository, facts_base_sha, sub_dirs)
    paths: set[str] = {"facts/repos.yml", "facts/public-tools.yml"}
    if include_codes:
        paths.add(f"facts/data/{product_slug}.codes.yml")
    for name, mode in top.get("facts/data", ()):
        if mode != DIRECTORY_MODE and name.endswith(".links.jsonl"):
            paths.add(f"facts/data/{name}")
    for slug in slugs:
        paths.add(f"facts/data/{slug}.docsmap.json")
        paths.add(f"facts/data/{slug}.links.jsonl")
        _collect_listed_product_files(paths, slug, listed)
    return frozenset(paths)


def _product_file_paths(
    github: GitHubIntegration,
    facts_repository: str,
    facts_base_sha: str,
    product_slug: str,
    *,
    include_codes: bool,
    include_cross_product: bool = False,
) -> frozenset[str]:
    if include_cross_product:
        return _cross_product_file_paths(
            github,
            facts_repository,
            facts_base_sha,
            product_slug,
            include_codes=include_codes,
        )
    outline_dir = f"facts/outline/{product_slug}"
    shards_dir = f"facts/facts/{product_slug}"
    listed = list_tree_directories(github, facts_repository, facts_base_sha, (outline_dir, shards_dir))
    paths: set[str] = {
        "facts/repos.yml",
        "facts/public-tools.yml",
        f"facts/data/{product_slug}.docsmap.json",
        f"facts/data/{product_slug}.links.jsonl",
    }
    if include_codes:
        paths.add(f"facts/data/{product_slug}.codes.yml")
    _collect_listed_product_files(paths, product_slug, listed)
    return frozenset(paths)


@contextmanager
def materialize_product_workspace(
    github: GitHubIntegration,
    facts_repository: str,
    facts_base_sha: str,
    product_slug: str,
    *,
    include_codes: bool = False,
    include_cross_product: bool = False,
) -> Iterator[tuple[Path, dict[str, bytes]]]:
    wanted_paths = _product_file_paths(
        github,
        facts_repository,
        facts_base_sha,
        product_slug,
        include_codes=include_codes,
        include_cross_product=include_cross_product,
    )
    tree = base_tree(
        github,
        facts_repository,
        facts_base_sha,
        wanted_paths,
        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
    )
    with tempfile.TemporaryDirectory(prefix="kw-facts-prod-") as tmp:
        repo_dir = Path(tmp) / "facts-repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        before_files: dict[str, bytes] = {}
        written_bytes = 0
        for rel_path, text in sorted(tree.texts.items()):
            if text is None or is_unsafe_path(rel_path):
                continue
            raw_bytes = text.encode("utf-8")
            written_bytes += len(raw_bytes)
            if written_bytes > facts_limits.MAX_MATERIALIZED_WORKSPACE_BYTES:
                raise DocsCommitFailed("materialized facts workspace exceeds MAX_MATERIALIZED_WORKSPACE_BYTES")
            dest = repo_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw_bytes)
            before_files[rel_path] = raw_bytes
        yield repo_dir, before_files


def snapshot_facts_files(repo_dir: Path) -> dict[str, bytes]:
    facts_root = repo_dir / "facts" if (repo_dir / "facts").is_dir() else repo_dir
    if not facts_root.is_dir():
        return {}
    snap: dict[str, bytes] = {}
    for file_path in sorted(facts_root.rglob("*")):
        if not file_path.is_file() or ".git" in file_path.parts or "facts-runs" in file_path.parts:
            continue
        snap[file_path.relative_to(repo_dir).as_posix()] = file_path.read_bytes()
    return snap


def diff_facts_files(repo_dir: Path, before_files: Mapping[str, bytes]) -> WriterChange | None:
    after_files = snapshot_facts_files(repo_dir)
    written = {rel_path: content for rel_path, content in after_files.items() if before_files.get(rel_path) != content}
    deleted = frozenset(rel_path for rel_path in before_files if rel_path not in after_files)
    if not written and not deleted:
        return None
    return WriterChange(written=written, deleted=deleted, patches={})


def read_source_files_at_commit(
    github: GitHubIntegration,
    repository: str,
    commit_sha: str,
    paths: Sequence[str],
    *,
    max_text_bytes: int | None = None,
) -> dict[str, str]:
    clean_paths = frozenset(norm for raw in paths if (norm := raw.lstrip("/")) and not is_unsafe_path(norm))
    if not clean_paths:
        return {}
    limit = facts_limits.MAX_SOURCE_FILE_BYTES if max_text_bytes is None else max_text_bytes
    tree = base_tree(github, repository, commit_sha, clean_paths, max_text_bytes=limit)
    return {path: text for path, text in tree.texts.items() if text is not None}


def _recover_diverged_settle_branch(
    github: GitHubIntegration,
    facts_repository: str,
    head_branch: str,
    commit: DocsCommit,
) -> WriterPullRequest | None:
    if advance_branch_ref(github, facts_repository, head_branch, commit, force=True):
        return None
    listed = github.get_open_pull_request_for_head(facts_repository, head_branch)
    if listed is not None and isinstance(listed.get("url"), str):
        return WriterPullRequest(number=int(listed["number"]), url=str(listed["url"]), head_branch=head_branch)
    raise DocsCommitFailed(f"knowledge writer branch {facts_repository}@{head_branch} diverged")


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
    force_update_existing: bool = False,
) -> WriterPullRequest:
    commit = build_commit(github, facts_repository, change, base_sha, message=commit_message[:255])
    if not publish_ref(github, facts_repository, head_branch, commit):
        if not (force_update_existing or head_branch.startswith("knowledge-writer/facts-settle-")):
            raise DocsCommitFailed(f"knowledge writer branch {facts_repository}@{head_branch} diverged")
        adopted = _recover_diverged_settle_branch(github, facts_repository, head_branch, commit)
        if adopted is not None:
            return adopted
    opened = open_or_adopt_repo_pr(
        github,
        facts_repository,
        title=pr_title,
        body=pr_body,
        head_branch=head_branch,
        base_branch=base_branch,
        draft=draft,
    )
    if isinstance(opened, GitHubStepFailed):
        raise WriterPullRequestFailed(f"knowledge writer facts pull request failed: {opened.step} {opened.status_code}")
    return opened


def is_facts_branch_absent(github: GitHubIntegration, facts_repository: str, head_branch: str) -> bool:
    try:
        response = github.api_request(
            "GET",
            f"/repos/{facts_repository}/git/ref/heads/{quote(head_branch, safe='/')}",
            endpoint="/repos/{owner}/{repo}/git/ref/heads/{branch}",
            timeout=COMMIT_TIMEOUT_SECONDS,
        )
    except GITHUB_READ_ERRORS:
        return False
    return response.status_code == 404


def delete_stale_facts_branch(
    github: GitHubIntegration,
    facts_repository: str,
    head_branch: str | None,
) -> bool:
    if not head_branch or not head_branch.startswith("knowledge-writer/"):
        return True
    try:
        response = github.api_request(
            "DELETE",
            f"/repos/{facts_repository}/git/refs/heads/{quote(head_branch, safe='/')}",
            endpoint="/repos/{owner}/{repo}/git/refs/heads/{branch}",
            timeout=COMMIT_TIMEOUT_SECONDS,
        )
    except GITHUB_READ_ERRORS:
        logger.warning(
            "knowledge_writer_stale_facts_branch_delete_failed",
            repository=facts_repository,
            head_branch=head_branch,
            exc_info=True,
        )
        return False
    if response.status_code == 422:
        return is_facts_branch_absent(github, facts_repository, head_branch)
    if response.status_code not in (204, 404):
        logger.warning(
            "knowledge_writer_stale_facts_branch_delete_unexpected_status",
            repository=facts_repository,
            head_branch=head_branch,
            status_code=response.status_code,
        )
        return False
    return True
