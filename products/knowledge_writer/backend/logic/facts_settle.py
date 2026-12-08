"""Settlement of staged derived-knowledge facts changes via reviewed pull requests."""

from __future__ import annotations

import hmac
import hashlib
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Literal
from uuid import UUID

import structlog
from pydantic import ValidationError

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.tasks.backend.facade import api as tasks_facade

from ...facts_cli.cli import check_caller_role
from ...facts_cli.codes import resolve_facts_root
from ...facts_cli.git_io import load_yaml_if_exists
from ...facts_cli.schema import CallerRole, FactsError, FactsWorkspace, SettleInput, SettleOutcome, SettleOutput
from ...facts_cli.settle_cmd import cmd_settle
from ...facts_cli.staged import load_staged_change
from .. import settings as kw_settings
from ..facade.contracts import TriagedFactsState
from ..feature_flags import facts_writes_flag_state
from ..settings import WriterSettings
from . import facts_limits
from .facts_github import (
    FactsPublishBranchFn,
    delete_stale_facts_branch,
    diff_facts_files,
    materialize_product_workspace,
    publish_facts_branch_pull_request,
    resolve_facts_branch_head,
)
from .facts_guard import FactsChangeRefused, read_artifact_bytes_bounded, validate_safe_run_id
from .facts_verify import prepare_merged_settle_workspace
from .github_prs import (
    WriterPullRequestFailed,
    docs_github,
    exceptions_sections,
    link_back_block,
    skipped_operations_sections,
    source_github,
)
from .product_scope import is_derived_knowledge_enabled
from .records import (
    BASE_SHA_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    SourceChange,
    StagedFactsChangePointer,
    staged_facts_pointer_json,
    stored_request,
    stored_source_change,
)
from .server_commit import DocsCommitFailed

logger = structlog.get_logger(__name__)


@frozen
class SettleWorkspace:
    repo_dir: Path
    base_sha: str
    before_files: dict[str, bytes]


SettleWorkspaceFn = Callable[[GitHubIntegration, str, str, str], AbstractContextManager[SettleWorkspace]]
SettlementStatus = Literal["merged", "closed", "aborted"]


@frozen
class PendingDerivedRun:
    task_id: UUID
    pointer: StagedFactsChangePointer


def find_pending_derived_run(
    writer: WriterSettings,
    *,
    docs_repository: str,
    pull_request_number: int,
) -> PendingDerivedRun | None:
    matched = tasks_facade.find_owner_origin_task_with_state_match(
        team_id=writer.team_id,
        created_by_id=writer.user_id,
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        key=STAGED_FACTS_CHANGE_STATE_KEY,
        entry_match={
            "docs_repository": docs_repository,
            "docs_pull_request_number": pull_request_number,
            "settled": False,
        },
    )
    if matched is None:
        return None
    task_id, raw = matched
    try:
        pointer = staged_facts_pointer_json.validate_python(raw)
    except ValidationError:
        logger.warning("knowledge_writer_staged_facts_pointer_invalid", task_id=str(task_id))
        return None
    if pointer.settled:
        return None
    return PendingDerivedRun(task_id=task_id, pointer=pointer)


def transition_staged_pointer(
    task_id: UUID,
    team_id: int,
    *,
    status: SettlementStatus,
    error: str | None = None,
) -> None:
    def _transition(cur: object) -> tuple[object, None]:
        if not isinstance(cur, dict):
            return cur, None
        try:
            pointer = staged_facts_pointer_json.validate_python(cur)
        except ValidationError:
            return {**cur, "settled": True, "settlement_status": status, "settle_error": error}, None
        updated = replace(pointer, settled=True, settlement_status=status, settle_error=error)
        return staged_facts_pointer_json.dump_python(updated, mode="json"), None

    tasks_facade.update_task_state_entry(task_id, team_id, STAGED_FACTS_CHANGE_STATE_KEY, _transition)


def mark_derived_run_settled(task_id: UUID, team_id: int) -> None:
    transition_staged_pointer(task_id, team_id, status="merged")


def settle_derived_pull_request_in_python(
    *,
    workspace: FactsWorkspace,
    product: str,
    run_id: str,
    pr_number: int,
    merged: bool,
    staged_path: Path,
    diff_path: Path | None = None,
) -> SettleOutput:
    role = workspace.role or CallerRole.SERVER
    check_caller_role(role, "settle")
    outcome = SettleOutcome.MERGED if merged else SettleOutcome.CLOSED
    return cmd_settle(
        workspace,
        SettleInput(
            product=product,
            run_id=run_id,
            pr_number=pr_number,
            outcome=outcome,
            staged_path=staged_path,
            diff_path=diff_path,
        ),
    )


def _read_and_verify_staged_bytes(pending: PendingDerivedRun, team_id: int) -> bytes:
    pointer = pending.pointer
    raw_staged = read_artifact_bytes_bounded(
        UUID(pointer.task_run_id),
        pending.task_id,
        team_id,
        artifact_entry=None,
        storage_path=pointer.storage_path,
        max_bytes=facts_limits.MAX_FACTS_CHANGE_BYTES,
        too_large_exc=lambda: FactsChangeRefused("change_too_large"),
    )
    actual_sha256 = hashlib.sha256(raw_staged).hexdigest()
    if not pointer.verified_sha256 or not hmac.compare_digest(actual_sha256, pointer.verified_sha256):
        raise FactsChangeRefused("staged_sha256_mismatch")
    return raw_staged


def _already_settled_output(
    facts_dir: Path,
    pointer: StagedFactsChangePointer,
    *,
    pull_request_number: int,
    merged: bool,
) -> SettleOutput | None:
    codes_file = facts_dir / "data" / f"{pointer.product}.codes.yml"
    try:
        raw = load_yaml_if_exists(codes_file, facts_limits.MAX_FACTS_BLOB_BYTES, label=codes_file.name)
    except FactsError:
        return None
    settled_map = raw.get("settledRuns") if isinstance(raw, Mapping) else None
    rec = settled_map.get(pointer.run_id) if isinstance(settled_map, Mapping) else None
    if not isinstance(rec, Mapping):
        return None
    expected = SettleOutcome.MERGED if merged else SettleOutcome.CLOSED
    if rec.get("pr") == pull_request_number and str(rec.get("outcome") or "") == expected.value:
        return SettleOutput(
            run_id=pointer.run_id,
            pr=pull_request_number,
            outcome=expected,
            facts=(),
            claims=(),
            code_referenced_hash=None,
        )
    return None


@contextmanager
def _default_settle_workspace(
    github: GitHubIntegration,
    facts_repository: str,
    facts_branch: str,
    product_slug: str,
) -> Iterator[SettleWorkspace]:
    base_sha = resolve_facts_branch_head(github, facts_repository, facts_branch)
    with materialize_product_workspace(
        github,
        facts_repository,
        base_sha,
        product_slug,
        include_codes=True,
    ) as (repo_dir, before_files):
        yield SettleWorkspace(repo_dir=repo_dir, base_sha=base_sha, before_files=before_files)


def _load_task_settle_context(
    task_id: UUID,
    team_id: int,
    pointer: StagedFactsChangePointer,
) -> tuple[TriagedFactsState | None, SourceChange]:
    triaged_facts: TriagedFactsState | None = None
    raw_req = tasks_facade.read_task_state_entry(task_id, team_id, REQUEST_STATE_KEY)
    if raw_req is not None:
        try:
            triaged_facts = stored_request(raw_req).triaged_facts
        except ValidationError:
            triaged_facts = None

    stored_src = stored_source_change(tasks_facade.read_task_state_entry(task_id, team_id, SOURCE_CHANGE_STATE_KEY))
    source_change = SourceChange(
        repository=pointer.source_repository or stored_src.repository,
        commit_sha=pointer.source_commit_sha or stored_src.commit_sha,
        author_login=stored_src.author_login,
    )
    return triaged_facts, source_change


def _publish_settled_register_pr(
    publish_fn: FactsPublishBranchFn,
    facts_gh: GitHubIntegration,
    pointer: StagedFactsChangePointer,
    *,
    base_sha: str,
    docs_repository: str,
    pull_request_number: int,
    merged: bool,
    outcome: SettleOutput,
    repo_dir: Path,
    before_files: dict[str, bytes],
) -> None:
    change = diff_facts_files(repo_dir, before_files)
    if change is None:
        return
    action_word = "merge" if merged else "close"
    docs_pr_url = f"https://github.com/{docs_repository}/pull/{pull_request_number}"
    head_branch = f"knowledge-writer/facts-settle-{pointer.product}-pr{pull_request_number}"
    title = (
        f"facts({pointer.product}): settle {pointer.run_id} on {docs_repository}#{pull_request_number} ({action_word})"
    )
    sections = [
        f"Register settlement ({action_word}) for {docs_pr_url}.",
        *exceptions_sections(outcome.exceptions),
        *skipped_operations_sections(outcome.skipped),
        link_back_block([docs_pr_url]),
    ]
    try:
        publish_fn(
            facts_gh,
            pointer.facts_repository,
            pointer.facts_branch,
            base_sha,
            head_branch,
            change,
            title,
            title,
            "\n\n".join(sections),
        )
    except DocsCommitFailed:
        existing = facts_gh.get_open_pull_request_for_head(pointer.facts_repository, head_branch)
        if existing is None or not isinstance(existing.get("url"), str):
            raise
        logger.info(
            "knowledge_writer_settle_pr_adopted_after_branch_divergence",
            repository=pointer.facts_repository,
            head_branch=head_branch,
            pull_request_number=existing.get("number"),
        )


def _resolve_merged_docs_target(
    task_id: UUID,
    team_id: int,
    repository: str,
    writer: WriterSettings,
    merge_commit_sha: str | None,
) -> tuple[str, str | None]:
    if repository.lower() == writer.docs_repository.lower():
        return repository, merge_commit_sha
    stored_docs_base = tasks_facade.read_task_state_entry(task_id, team_id, BASE_SHA_STATE_KEY)
    docs_sha = stored_docs_base if isinstance(stored_docs_base, str) and stored_docs_base else None
    return writer.docs_repository, docs_sha


def _execute_settle_in_workspace(
    *,
    pending: PendingDerivedRun,
    team_id: int,
    writer: WriterSettings,
    repository: str,
    pull_request_number: int,
    merged: bool,
    merge_commit_sha: str | None,
    facts_dir: Path,
    repo_dir: Path,
    staged_path: Path,
    use_server_merged_workspace: bool,
) -> SettleOutput:
    pointer = pending.pointer
    if merged and use_server_merged_workspace:
        staged = load_staged_change(staged_path)
        triaged_facts, source_change = _load_task_settle_context(pending.task_id, team_id, pointer)
        target_docs_repo, target_docs_sha = _resolve_merged_docs_target(
            pending.task_id, team_id, repository, writer, merge_commit_sha
        )
        docs_gh = docs_github(team_id, target_docs_repo.split("/", 1)[0], priority=Priority.CRITICAL)
        src_gh = source_github(team_id, source_change, target_docs_repo)
        with prepare_merged_settle_workspace(
            facts_dir=facts_dir,
            staged=staged,
            product_slug=pointer.product,
            run_id=pointer.run_id,
            docs_gh=docs_gh,
            docs_repository=target_docs_repo,
            merge_commit_sha=target_docs_sha,
            source_gh=src_gh,
            source_repository=source_change.repository,
            source_commit_sha=source_change.commit_sha,
            triaged_facts=triaged_facts,
        ) as (workspace, diff_path):
            return settle_derived_pull_request_in_python(
                workspace=workspace,
                product=pointer.product,
                run_id=pointer.run_id,
                pr_number=pull_request_number,
                merged=True,
                staged_path=staged_path,
                diff_path=diff_path,
            )
    return settle_derived_pull_request_in_python(
        workspace=FactsWorkspace(
            facts_dir=facts_dir,
            docs_dir=repo_dir,
            source_dirs={},
            role=CallerRole.SERVER,
            run_id=pointer.run_id,
        ),
        product=pointer.product,
        run_id=pointer.run_id,
        pr_number=pull_request_number,
        merged=merged,
        staged_path=staged_path,
    )


def _abort_staged_pointer(
    pending: PendingDerivedRun,
    team_id: int,
    facts_gh: GitHubIntegration,
    err: FactsChangeRefused | FactsError,
) -> FactsChangeRefused:
    reason = err.reason if isinstance(err, FactsChangeRefused) else str(err)
    transition_staged_pointer(pending.task_id, team_id, status="aborted", error=reason)
    delete_stale_facts_branch(facts_gh, pending.pointer.facts_repository, pending.pointer.facts_head_branch)
    return err if isinstance(err, FactsChangeRefused) else FactsChangeRefused(reason)


def settle_derived_register_if_staged(
    team_id: int,
    repository: str,
    pull_request_number: int,
    *,
    merged: bool,
    merge_commit_sha: str | None = None,
    workspace_fn: SettleWorkspaceFn | None = None,
    publish_fn: FactsPublishBranchFn | None = None,
) -> SettleOutput | None:
    writer = kw_settings.writer_settings()
    if writer is None or writer.team_id != team_id or not writer.facts_repository:
        return None
    team = Team.objects.get(id=team_id)
    if not is_derived_knowledge_enabled(team, facts_repository=writer.facts_repository):
        return None
    is_facts_writes_on = facts_writes_flag_state(team)
    if is_facts_writes_on is None:
        raise WriterPullRequestFailed("knowledge writer could not read the facts writes flag before settling register")
    pending = find_pending_derived_run(writer, docs_repository=repository, pull_request_number=pull_request_number)
    if pending is None:
        return None

    pointer = pending.pointer
    facts_gh = docs_github(team_id, pointer.facts_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if facts_gh is None:
        raise WriterPullRequestFailed("knowledge writer lost its facts GitHub integration before settling register")
    if not is_facts_writes_on:
        if not delete_stale_facts_branch(facts_gh, pointer.facts_repository, pointer.facts_head_branch):
            raise WriterPullRequestFailed(
                "knowledge writer could not withdraw the facts branch before aborting register"
            )
        transition_staged_pointer(pending.task_id, team_id, status="aborted", error="facts_writes_disabled")
        return None

    open_ws = workspace_fn or _default_settle_workspace
    do_publish = publish_fn or publish_facts_branch_pull_request
    target_status: SettlementStatus = "merged" if merged else "closed"
    try:
        validate_safe_run_id(pointer.run_id)
        raw_staged = _read_and_verify_staged_bytes(pending, team_id)
        with open_ws(facts_gh, pointer.facts_repository, pointer.facts_branch, pointer.product) as ws:
            repo_dir, base_sha, before_files = ws.repo_dir, ws.base_sha, ws.before_files
            facts_dir = resolve_facts_root(repo_dir)
            if (
                existing := _already_settled_output(
                    facts_dir, pointer, pull_request_number=pull_request_number, merged=merged
                )
            ) is not None:
                transition_staged_pointer(pending.task_id, team_id, status=target_status)
                delete_stale_facts_branch(facts_gh, pointer.facts_repository, pointer.facts_head_branch)
                return existing

            with tempfile.TemporaryDirectory(prefix="kw-staged-") as tmp:
                staged_path = Path(tmp) / "facts-change.json"
                staged_path.write_bytes(raw_staged)
                outcome = _execute_settle_in_workspace(
                    pending=pending,
                    team_id=team_id,
                    writer=writer,
                    repository=repository,
                    pull_request_number=pull_request_number,
                    merged=merged,
                    merge_commit_sha=merge_commit_sha,
                    facts_dir=facts_dir,
                    repo_dir=repo_dir,
                    staged_path=staged_path,
                    use_server_merged_workspace=workspace_fn is None,
                )
            _publish_settled_register_pr(
                do_publish,
                facts_gh,
                pointer,
                base_sha=base_sha,
                docs_repository=repository,
                pull_request_number=pull_request_number,
                merged=merged,
                outcome=outcome,
                repo_dir=repo_dir,
                before_files=before_files,
            )
    except (FactsChangeRefused, FactsError) as err:
        raise _abort_staged_pointer(pending, team_id, facts_gh, err) from err

    transition_staged_pointer(pending.task_id, team_id, status=target_status)
    delete_stale_facts_branch(facts_gh, pointer.facts_repository, pointer.facts_head_branch)
    logger.info(
        "knowledge_writer_derived_pr_settled",
        team_id=team_id,
        repository=repository,
        pull_request_number=pull_request_number,
        merged=merged,
        run_id=pointer.run_id,
        product=pointer.product,
    )
    return outcome
