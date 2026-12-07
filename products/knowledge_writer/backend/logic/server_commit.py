import base64
from collections.abc import Mapping
from urllib.parse import quote

import structlog

from posthog.dataclasses import frozen
from posthog.models.integration import GitHubIntegration, GitHubIntegrationError

from .docs_pages import ancestor_directories
from .writer_change import WriterChange

logger = structlog.get_logger(__name__)

REGULAR_FILE_MODE = 0o100644
DIRECTORY_MODE = 0o040000
REGULAR_FILE_TREE_MODE = "100644"
GRAPHQL_TIMEOUT_SECONDS = 60
COMMIT_TIMEOUT_SECONDS = 60
BASE_TREE_BATCH_PATHS = 100
MAX_REFUSAL_CHARACTERS = 300
LARGE_BLOB_THRESHOLD_BYTES = 1_048_576

DEFAULT_BRANCH_HEAD_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { defaultBranchRef { target { oid } } }
}"""

NAMED_BRANCH_HEAD_QUERY = """query($owner: String!, $name: String!, $ref: String!) {
  repository(owner: $owner, name: $name) { ref(qualifiedName: $ref) { target { oid } } }
}"""

UPDATE_REFS_MUTATION = """mutation($repositoryId: ID!, $refUpdates: [RefUpdate!]!) {
  updateRefs(input: {repositoryId: $repositoryId, refUpdates: $refUpdates}) { clientMutationId }
}"""


class DocsCommitFailed(Exception):
    pass


@frozen
class DocsCommit:
    sha: str
    tree_sha: str
    base_sha: str


@frozen
class BaseEntry:
    mode: int
    oid: str


@frozen
class BaseTree:
    entries: Mapping[str, BaseEntry | None]
    texts: Mapping[str, str | None]


def docs_branch_head(
    github: GitHubIntegration,
    docs_repository: str,
    *,
    branch: str | None = None,
) -> str | None:
    owner, name = docs_repository.split("/", 1)
    if branch:
        qualified = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
        repository = github._gh_graphql(
            NAMED_BRANCH_HEAD_QUERY,
            {"owner": owner, "name": name, "ref": qualified},
            endpoint="/graphql:knowledgeWriterBranchHead",
        ).get("repository")
        ref_key = "ref"
    else:
        repository = github._gh_graphql(
            DEFAULT_BRANCH_HEAD_QUERY, {"owner": owner, "name": name}, endpoint="/graphql:knowledgeWriterBaseHead"
        ).get("repository")
        ref_key = "defaultBranchRef"
    if repository is None:
        return None
    target = (repository.get(ref_key) or {}).get("target") or {}
    oid = target.get("oid")
    if not isinstance(oid, str):
        raise GitHubIntegrationError(f"knowledge writer could not read the branch head of {docs_repository}")
    return oid


def base_tree(
    github: GitHubIntegration,
    docs_repository: str,
    base_sha: str,
    paths: frozenset[str],
    *,
    max_text_bytes: int | None = None,
) -> BaseTree:
    directories = sorted({directory for path in paths for directory in ancestor_directories(path)})
    texts_wanted = sorted(paths)
    expressions_by_alias: dict[str, str] = {
        **{f"d{index}": f"{base_sha}:{directory}" for index, directory in enumerate(directories)},
        **{f"t{index}": f"{base_sha}:{path}" for index, path in enumerate(texts_wanted)},
    }
    aliases = list(expressions_by_alias)
    owner, name = docs_repository.split("/", 1)
    repository: dict = {}
    for batch_start in range(0, len(aliases), BASE_TREE_BATCH_PATHS):
        batch_aliases = aliases[batch_start : batch_start + BASE_TREE_BATCH_PATHS]
        repository.update(
            base_tree_objects(
                github,
                base_tree_query(batch_aliases),
                {"owner": owner, "name": name, **{alias: expressions_by_alias[alias] for alias in batch_aliases}},
            )
        )
    listed: dict[str, BaseEntry] = {}
    for index, directory in enumerate(directories):
        for entry in (repository.get(f"d{index}") or {}).get("entries") or []:
            listed[f"{directory}/{entry['name']}" if directory else entry["name"]] = BaseEntry(
                mode=int(entry["mode"]), oid=str(entry["oid"])
            )
    every_path = paths | {directory for directory in directories if directory}
    return BaseTree(
        entries={path: listed.get(path) for path in every_path},
        texts={
            path: blob_text(github, docs_repository, repository.get(f"t{index}"), max_text_bytes)
            for index, path in enumerate(texts_wanted)
        },
    )


def base_tree_query(aliases: list[str]) -> str:
    declared = "".join(f", ${alias}: String!" for alias in aliases)
    selected = " ".join(
        f"{alias}: object(expression: ${alias}) {{ ... on Tree {{ entries {{ name mode oid }} }} }}"
        if alias.startswith("d")
        else f"{alias}: object(expression: ${alias}) {{ ... on Blob {{ oid byteSize text isBinary isTruncated }} }}"
        for alias in aliases
    )
    return f"query($owner: String!, $name: String!{declared}) {{ repository(owner: $owner, name: $name) {{ {selected} }} }}"


def base_tree_objects(github: GitHubIntegration, query: str, variables: dict[str, str]) -> dict:
    response = github.api_request(
        "POST",
        "/graphql",
        endpoint="/graphql:knowledgeWriterBaseTree",
        json_body={"query": query, "variables": variables},
        timeout=GRAPHQL_TIMEOUT_SECONDS,
        retry_transient=True,
    )
    if response.status_code != 200:
        raise DocsCommitFailed(f"knowledge writer could not read the docs base tree: {response.status_code}")
    body = response.json()
    repository = (body.get("data") or {}).get("repository")
    if body.get("errors") or not isinstance(repository, dict):
        raise DocsCommitFailed("knowledge writer could not read the whole docs base tree")
    return repository


def blob_text(
    github: GitHubIntegration, docs_repository: str, blob: object, max_text_bytes: int | None = None
) -> str | None:
    if not isinstance(blob, dict) or blob.get("isBinary"):
        return None
    if max_text_bytes is not None and int(blob.get("byteSize") or 0) > max_text_bytes:
        return None
    if blob.get("isTruncated"):
        return full_blob_text(github, docs_repository, str(blob["oid"]))
    text = blob.get("text")
    return text if isinstance(text, str) else None


def full_blob_text(github: GitHubIntegration, docs_repository: str, oid: str) -> str | None:
    response = github.api_request(
        "GET",
        f"/repos/{docs_repository}/git/blobs/{oid}",
        endpoint="/repos/{owner}/{repo}/git/blobs/{file_sha}",
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        raise DocsCommitFailed(f"knowledge writer could not read a docs base blob: {response.status_code}")
    try:
        return base64.b64decode(response.json()["content"]).decode("utf-8")
    except UnicodeDecodeError:
        return None


def build_commit(
    github: GitHubIntegration,
    docs_repository: str,
    change: WriterChange,
    base_sha: str,
    *,
    message: str,
) -> DocsCommit:
    base_commit = github.api_request(
        "GET",
        f"/repos/{docs_repository}/git/commits/{base_sha}",
        endpoint="/repos/{owner}/{repo}/git/commits/{commit_sha}",
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    if base_commit.status_code != 200:
        raise DocsCommitFailed(f"knowledge writer could not read the docs base commit: {base_commit.status_code}")
    base_tree_sha = str(base_commit.json()["tree"]["sha"])
    if not change.written and not change.deleted:
        tree_sha = base_tree_sha
    else:
        tree = github.api_request(
            "POST",
            f"/repos/{docs_repository}/git/trees",
            endpoint="/repos/{owner}/{repo}/git/trees",
            json_body={
                "base_tree": base_tree_sha,
                "tree": tree_entries(change, github, docs_repository),
            },
            timeout=COMMIT_TIMEOUT_SECONDS,
            retry_transient=True,
        )
        if tree.status_code != 201:
            raise DocsCommitFailed(f"knowledge writer could not create its docs tree: {tree.status_code}")
        tree_sha = str(tree.json()["sha"])
    commit = github.api_request(
        "POST",
        f"/repos/{docs_repository}/git/commits",
        endpoint="/repos/{owner}/{repo}/git/commits",
        json_body={"message": message, "tree": tree_sha, "parents": [base_sha]},
        timeout=COMMIT_TIMEOUT_SECONDS,
        retry_transient=True,
    )
    if commit.status_code != 201:
        raise DocsCommitFailed(f"knowledge writer could not create its docs commit: {commit.status_code}")
    return DocsCommit(sha=str(commit.json()["sha"]), tree_sha=tree_sha, base_sha=base_sha)


def _upload_large_blob(github: GitHubIntegration, docs_repository: str, content: bytes) -> str:
    created = github.api_request(
        "POST",
        f"/repos/{docs_repository}/git/blobs",
        endpoint="/repos/{owner}/{repo}/git/blobs",
        json_body={"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"},
        timeout=COMMIT_TIMEOUT_SECONDS,
        retry_transient=True,
    )
    if created.status_code != 201:
        raise DocsCommitFailed(f"knowledge writer could not upload a large git blob: {created.status_code}")
    return str(created.json()["sha"])


def tree_entries(
    change: WriterChange,
    github: GitHubIntegration | None = None,
    docs_repository: str = "",
) -> list[dict[str, str | None]]:
    written: list[dict[str, str | None]] = []
    for path, content in change.written.items():
        if github is not None and docs_repository and len(content) > LARGE_BLOB_THRESHOLD_BYTES:
            blob_sha = _upload_large_blob(github, docs_repository, content)
            written.append({"path": path, "mode": REGULAR_FILE_TREE_MODE, "type": "blob", "sha": blob_sha})
        else:
            written.append(
                {"path": path, "mode": REGULAR_FILE_TREE_MODE, "type": "blob", "content": content.decode("utf-8")}
            )
    deleted: list[dict[str, str | None]] = [
        {"path": path, "mode": REGULAR_FILE_TREE_MODE, "type": "blob", "sha": None} for path in change.deleted
    ]
    return sorted([*written, *deleted], key=lambda entry: str(entry["path"]))


def publish_ref(github: GitHubIntegration, docs_repository: str, head_branch: str, commit: DocsCommit) -> bool:
    published = github.api_request(
        "POST",
        f"/repos/{docs_repository}/git/refs",
        endpoint="/repos/{owner}/{repo}/git/refs",
        json_body={"ref": f"refs/heads/{head_branch}", "sha": commit.sha},
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    if published.status_code == 201:
        return True
    if published.status_code != 422:
        raise DocsCommitFailed(f"knowledge writer could not publish its docs branch: {published.status_code}")
    branch_tip = read_branch_tip(github, docs_repository, head_branch)
    if branch_tip is None:
        raise DocsCommitFailed(
            f"knowledge writer could not create its docs branch: 422 {published.text[:MAX_REFUSAL_CHARACTERS]}"
        )
    return holds_commit_content(github, docs_repository, branch_tip, commit)


def update_ref(
    github: GitHubIntegration, docs_repository: str, repository_node_id: str, head_branch: str, commit: DocsCommit
) -> bool:
    if is_ref_updated(github, repository_node_id, head_branch, commit):
        return True
    branch_tip = read_branch_tip(github, docs_repository, head_branch)
    if branch_tip is None:
        return False
    if branch_tip == commit.base_sha:
        raise DocsCommitFailed("knowledge writer could not update its docs branch")
    return holds_commit_content(github, docs_repository, branch_tip, commit)


def is_ref_updated(github: GitHubIntegration, repository_node_id: str, head_branch: str, commit: DocsCommit) -> bool:
    ref_update = {
        "name": f"refs/heads/{head_branch}",
        "beforeOid": commit.base_sha,
        "afterOid": commit.sha,
        "force": False,
    }
    try:
        reply = github._gh_graphql(
            UPDATE_REFS_MUTATION,
            {"repositoryId": repository_node_id, "refUpdates": [ref_update]},
            endpoint="/graphql:updateRefs",
            retry_transient=False,
        )
    except GitHubIntegrationError as error:
        logger.warning("knowledge_writer_ref_update_refused", head_branch=head_branch, error=str(error))
        return False
    return reply.get("updateRefs") is not None


def branch_holds_commit(github: GitHubIntegration, docs_repository: str, head_branch: str, commit: DocsCommit) -> bool:
    branch_tip = read_branch_tip(github, docs_repository, head_branch)
    return branch_tip is not None and holds_commit_content(github, docs_repository, branch_tip, commit)


def read_branch_tip(github: GitHubIntegration, docs_repository: str, head_branch: str) -> str | None:
    existing = github.api_request(
        "GET",
        f"/repos/{docs_repository}/git/ref/heads/{quote(head_branch, safe='/')}",
        endpoint="/repos/{owner}/{repo}/git/ref/heads/{branch}",
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    if existing.status_code == 404:
        return None
    if existing.status_code != 200:
        raise DocsCommitFailed(f"knowledge writer could not read its docs branch: {existing.status_code}")
    return existing.json()["object"]["sha"]


def advance_branch_ref(
    github: GitHubIntegration,
    repository: str,
    branch: str,
    commit: DocsCommit,
    *,
    force: bool = False,
) -> bool:
    updated = github.api_request(
        "PATCH",
        f"/repos/{repository}/git/refs/heads/{quote(branch, safe='/')}",
        endpoint="/repos/{owner}/{repo}/git/refs/heads/{branch}",
        json_body={"sha": commit.sha, "force": force},
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    if updated.status_code == 200:
        return True
    if updated.status_code == 422:
        return False
    raise DocsCommitFailed(f"knowledge writer could not advance {repository}@{branch}: {updated.status_code}")


def holds_commit_content(github: GitHubIntegration, docs_repository: str, branch_sha: str, commit: DocsCommit) -> bool:
    head = github.api_request(
        "GET",
        f"/repos/{docs_repository}/git/commits/{branch_sha}",
        endpoint="/repos/{owner}/{repo}/git/commits/{commit_sha}",
        timeout=COMMIT_TIMEOUT_SECONDS,
    )
    if head.status_code != 200:
        raise DocsCommitFailed(f"knowledge writer could not read its docs branch head: {head.status_code}")
    head_commit = head.json()
    parent_shas = [parent["sha"] for parent in head_commit["parents"]]
    return head_commit["tree"]["sha"] == commit.tree_sha and parent_shas == [commit.base_sha]
