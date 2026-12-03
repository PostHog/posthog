"""Read selected repositories' recent Git history from an offline, credential-free workspace."""

import re
import math
import shlex
import logging
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Semaphore
from time import monotonic
from uuid import uuid4

from billiard.exceptions import SoftTimeLimitExceeded

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationManager
from posthog.models.github_integration_base import _is_safe_github_repo_path
from posthog.models.integration import GitHubIntegration

from products.tasks.backend.logic.services.repo_commit_activity import (
    _EMPTY_SHALLOW_WINDOW_RE,
    RepositoryCommitActivityError,
    _clone_command,
)
from products.tasks.backend.logic.services.sandbox import SandboxBase, SandboxConfig, SandboxTemplate, get_sandbox_class

logger = logging.getLogger(__name__)

_ROOT = "/tmp/posthog-identity-history"
_SOURCE = f"{_ROOT}/source"
_PACK = f"{_ROOT}/history.pack"
_DAYS = 180
_MAX_REPOS = 3
_MAX_PACK_BYTES = 64 * 1024 * 1024
_CHUNK_BYTES = 4 * 1024 * 1024
_PREPARE_SECONDS = 10 * 60
_QUERY_BYTES = 16 * 1024
_SHA = re.compile(r"[a-f0-9]{40}")


def _timeout(deadline: float) -> int:
    seconds = math.ceil(deadline - monotonic())
    if seconds <= 0:
        raise RepositoryCommitActivityError("Repository history preparation timed out.")
    return seconds


@contextmanager
def _sandbox(config: SandboxConfig) -> Iterator[SandboxBase]:
    sandbox = get_sandbox_class().create(config)
    try:
        yield sandbox
    finally:
        try:
            sandbox.destroy()
        except Exception:
            logger.warning("repository_history_destroy_failed", extra={"sandbox_id": sandbox.id})


def _run(sandbox: SandboxBase, command: str, *, timeout: int, limit: int = 1024) -> str:
    result = sandbox.execute_bounded(command, timeout_seconds=timeout, max_output_bytes=limit)
    if result.exit_code:
        raise RepositoryCommitActivityError("The Git history operation failed.")
    return result.stdout


class _OfflineRepositoryHistory:
    def __init__(self, sandbox: SandboxBase | None, directories: dict[str, str | None]) -> None:
        self._sandbox = sandbox
        self._directories = directories
        self.repositories = tuple(directories)
        self._query_budget = Semaphore(32)

    def _query(self, repository: str, args: list[str], timeout_seconds: int, *, exclude_shallow: bool = False) -> str:
        if timeout_seconds < 1:
            raise RepositoryCommitActivityError("The history query deadline was reached.")
        if repository not in self.repositories or self._sandbox is None:
            raise ValueError("This repository has no prepared history.")
        if not self._query_budget.acquire(blocking=False):
            raise RepositoryCommitActivityError("The repository history query limit was reached.")
        directory = self._directories[repository]
        if directory is None:
            return ""
        git = shlex.join(
            [
                "env",
                "-i",
                "PATH=/usr/bin:/bin",
                "HOME=/tmp",
                "GIT_CONFIG_NOSYSTEM=1",
                "GIT_CONFIG_GLOBAL=/dev/null",
                "git",
                "-C",
                directory,
                "--no-pager",
                "--literal-pathspecs",
                *args,
            ]
        )
        if exclude_shallow:
            # Git treats shallow boundaries as root commits and credits them with every path in their tree.
            shallow = shlex.quote(f"{directory}/.git/shallow")
            git = f"{{ if test -f {shallow}; then sed 's/^/^/' {shallow}; fi; }} | {git}"
        # Drain the remaining output so pipefail preserves genuine Git failures when a response is truncated.
        text = _run(
            self._sandbox,
            f"set -o pipefail; {git} | {{ head -c {_QUERY_BYTES + 1}; cat >/dev/null; }}",
            timeout=min(20, timeout_seconds),
            limit=_QUERY_BYTES + 1,
        )
        output = text.encode()
        if len(output) > _QUERY_BYTES:
            return output[: _QUERY_BYTES - 32].decode(errors="ignore") + "\n[Git output truncated.]"
        return text

    def shortlog(self, repository: str, *, timeout_seconds: int = 20) -> str:
        return self._query(repository, ["shortlog", "-sne", f"--since={_DAYS} days ago", "HEAD"], timeout_seconds)

    def _changed_paths(self, repository: str, args: list[str], timeout_seconds: int) -> str:
        return self._query(
            repository,
            ["log", "--stdin", "--no-ext-diff", "--no-renames", "--diff-merges=first-parent", "--name-only", *args],
            timeout_seconds,
            exclude_shallow=True,
        )

    def show_commit(self, repository: str, sha: str, *, timeout_seconds: int = 20) -> str:
        if not _SHA.fullmatch(sha):
            raise ValueError("Provide the full lowercase Git commit SHA.")
        return self._changed_paths(
            repository,
            ["--no-walk", "--max-count=1", "--ignore-missing", "--format=", f"{sha}^{{commit}}", "--"],
            timeout_seconds,
        ).strip("\n")

    def log(
        self, repository: str, path: str | None = None, *, author: str | None = None, timeout_seconds: int = 20
    ) -> str:
        args = [
            "--max-count=100",
            f"--since={_DAYS} days ago",
            "--format=%H%x09%cI%x09%an%x09%ae%x09%s",
        ]
        if author is not None:
            if not author or not author.isprintable() or len(author) > 160:
                raise ValueError("Provide a printable author name or email of up to 160 characters.")
            args.extend(["--fixed-strings", f"--author={author}"])
        args.extend(["HEAD", "--"])
        if path is not None:
            path = path.removeprefix("./").rstrip("/")
            if (
                len(path) > 512
                or not path.isprintable()
                or "\\" in path
                or {"", ".", ".."}.intersection(path.split("/"))
            ):
                raise ValueError("The history path must be a repository-relative file or directory.")
            args.append(path)
        return self._changed_paths(repository, args, timeout_seconds)


@frozen
class _HistoryPackManifest:
    tip: str
    shallow_boundaries: tuple[str, ...]
    size_bytes: int


def _export(prep: SandboxBase, repository: str, deadline: float) -> _HistoryPackManifest | None:
    clone = _clone_command(repository, f"--no-tags --shallow-since='{_DAYS} days ago'", target=_SOURCE)
    tip_clone = _clone_command(repository, "--no-tags --depth=1", target=_SOURCE)
    # rev-list enumerates the default branch's commits and trees. Its object list, rather than the
    # clone directory or its original pack, determines exactly what crosses into the offline sandbox.
    command = f"""set -eo pipefail
ulimit -f {_MAX_PACK_BYTES // 1024}
mkdir -p {_ROOT}
if ! ( {clone} ) 2>{_ROOT}/clone.err; then
    grep -Eq {shlex.quote(_EMPTY_SHALLOW_WINDOW_RE.pattern)} {_ROOT}/clone.err
    ( {tip_clone} ) >/dev/null 2>&1
    recent=$(git -C {_SOURCE} log -1 --since='{_DAYS} days ago' --format=%H)
    test -z "$recent"
    echo EMPTY
    exit 0
fi
cd {_SOURCE}
if ! git rev-parse --verify --quiet HEAD >/dev/null; then
    refs=$(git for-each-ref --format='%(refname)')
    test -z "$refs"
    echo EMPTY
    exit 0
fi
git rev-list --objects --no-object-names --filter=blob:none HEAD | git pack-objects --stdout > {_PACK}
split -b {_CHUNK_BYTES} -d -a 3 {_PACK} {_ROOT}/part-
git rev-parse --verify 'HEAD^{{commit}}'
wc -c < {_PACK}
if test -f .git/shallow; then cat .git/shallow; fi"""
    lines = _run(prep, command, timeout=_timeout(deadline), limit=64 * 1024).splitlines()
    if lines == ["EMPTY"]:
        return None
    if len(lines) < 2 or not _SHA.fullmatch(lines[0]) or not lines[1].strip().isdecimal():
        raise RepositoryCommitActivityError("Invalid history export metadata.")
    size = int(lines[1].strip())
    if not 0 < size <= _MAX_PACK_BYTES or not all(_SHA.fullmatch(sha) for sha in lines[2:]):
        raise RepositoryCommitActivityError("Invalid history pack or shallow boundaries.")
    return _HistoryPackManifest(tip=lines[0], shallow_boundaries=tuple(lines[2:]), size_bytes=size)


def _copy_pack(prep: SandboxBase, offline: SandboxBase, directory: str, size: int, deadline: float) -> None:
    for index, start in enumerate(range(0, size, _CHUNK_BYTES)):
        _timeout(deadline)
        expected = min(_CHUNK_BYTES, size - start)
        chunk = prep.read_file(f"{_ROOT}/part-{index:03d}", max_bytes=expected)
        if chunk is None or len(chunk) != expected:
            raise RepositoryCommitActivityError("Incomplete history pack transfer.")
        result = offline.write_file(f"{directory}/part-{index:03d}", chunk)
        if result.exit_code:
            raise RepositoryCommitActivityError("Could not load history pack.")


def _install(
    prep: SandboxBase, offline: SandboxBase, directory: str, manifest: _HistoryPackManifest, deadline: float
) -> None:
    _run(offline, f"rm -rf {directory} && git init --quiet --template= {directory}", timeout=_timeout(deadline))
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        # A per-command timeout forces Modal to send thousands of base64 shell commands. Apply the
        # shared deadline to the native filesystem transfer instead. A failed repo is never published.
        pool.submit(_copy_pack, prep, offline, directory, manifest.size_bytes, deadline).result(
            timeout=_timeout(deadline)
        )
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if manifest.shallow_boundaries:
        result = offline.write_file(
            f"{directory}/.git/shallow",
            ("\n".join(manifest.shallow_boundaries) + "\n").encode(),
            timeout_seconds=_timeout(deadline),
        )
        if result.exit_code:
            raise RepositoryCommitActivityError("Could not load shallow history boundaries.")
    _run(
        offline,
        f"set -eo pipefail; cd {directory}; cat part-* | git index-pack --stdin; rm part-*; git update-ref HEAD {manifest.tip}; git cat-file -e 'HEAD^{{tree}}'",
        timeout=_timeout(deadline),
    )


@contextmanager
def open_repository_history(
    *, team_id: int, integration_id: int, repositories: Sequence[str]
) -> Iterator[_OfflineRepositoryHistory]:
    if not repositories:
        yield _OfflineRepositoryHistory(None, {})
        return
    record = IntegrationManager.github.oauth.get(team_id, integration_id)
    github = GitHubIntegration(record, source="repo_history", priority=Priority.BATCH)
    org = github.organization().strip().lower()
    selected = list(dict.fromkeys(repositories))
    if len(selected) > _MAX_REPOS or any(
        not _is_safe_github_repo_path(repo) or repo.split("/")[0].lower() != org for repo in selected
    ):
        raise ValueError("Select up to three repositories from the connected GitHub organization.")
    deadline = monotonic() + _PREPARE_SECONDS
    run = uuid4().hex
    config = SandboxConfig(
        name=f"identity-history-{run}",
        template=SandboxTemplate.SLIM_BASE,
        block_network=True,
        ttl_seconds=30 * 60,
        default_execution_timeout_seconds=30,
    )
    ready: dict[str, str | None] = {}
    with _sandbox(config) as offline:
        for index, repository in enumerate(selected):
            directory = f"{_ROOT}/repo-{index}"
            try:
                _timeout(deadline)
                token = github.mint_scoped_installation_credential(
                    {"contents": "read", "metadata": "read"}, repositories=[repository.split("/")[1]]
                )
                prepare = SandboxConfig(
                    name=f"identity-prep-{uuid4().hex}",
                    template=SandboxTemplate.SLIM_BASE,
                    environment_variables={"GITHUB_TOKEN": token.token},
                    outbound_domain_allowlist=["github.com"],
                    ttl_seconds=_timeout(deadline),
                    default_execution_timeout_seconds=30,
                )
                with _sandbox(prepare) as prep:
                    manifest = _export(prep, repository, deadline)
                    if manifest is None:
                        ready[repository] = None
                        continue
                    _install(prep, offline, directory, manifest, deadline)
                    ready[repository] = directory
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.warning("repository_history_unavailable", extra={"repository": repository})
                _run(offline, f"rm -rf {directory}", timeout=10)
        if not ready:
            raise RepositoryCommitActivityError("Could not prepare Git history for the selected repositories.")
        yield _OfflineRepositoryHistory(offline, ready)
