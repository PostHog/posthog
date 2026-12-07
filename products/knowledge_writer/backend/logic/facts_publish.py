"""Two-repository (facts + docs) draft validation, verification, telemetry, and PR publication."""

from __future__ import annotations

import re
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Protocol
from uuid import UUID

import yaml

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.models.integration import GitHubIntegration
from posthog.models.team import Team

from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

from ...facts_cli.codes import YAML_LOADER
from ...facts_cli.schema import StagedException, VerifyOutput
from ..feature_flags import open_pull_requests_flag_state
from ..settings import WriterSettings
from . import facts_limits
from .docs_pages import extra_pages
from .facts_guard import (
    FactsChangeManifest,
    FactsChangeRefused,
    facts_change_artifact,
    guard_facts_change,
    parse_facts_change,
    read_artifact_bytes_bounded,
    validate_safe_run_id,
)
from .facts_verify import verify_two_repo_staged_change
from .github_prs import (
    AUTHOR_FLAG_UNREADABLE,
    AUTHOR_NOT_OPTED_IN,
    OPEN_PULL_REQUESTS_OFF,
    AuthorReview,
    DraftAttempt,
    DraftFlags,
    DraftOutcome,
    GitHubStepFailed,
    WriterPullRequestFailed,
    author_opt_in_state,
    changed_files_for,
    companion_block,
    docs_github,
    exceptions_sections,
    github_app_login,
    head_texts,
    is_transient_review_failure,
    link_back_block,
    open_or_adopt_repo_pr,
    patch_companion_link_on_pr,
    publication_check,
    pull_request_body,
    record_pull_request_failure,
    refuse_publication,
    reported_step_failure,
    request_author_review,
    routed_page_keys,
    source_github,
    store_draft_content,
)
from .grounding import ground_draft
from .records import (
    BASE_SHA_STATE_KEY,
    DOCS_CONTENT_ROOT_STATE_KEY,
    FACTS_BASE_BRANCH_STATE_KEY,
    FACTS_BASE_SHA_STATE_KEY,
    FACTS_HEAD_BRANCH_STATE_KEY,
    FACTS_PULL_REQUEST_STATE_KEY,
    FACTS_RUN_ID_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    PUBLISH_STAGE_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    PULL_REQUEST_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    DocsRequest,
    SourceChange,
    StagedFactsChangePointer,
    WriterPullRequest,
    pull_request_json,
    staged_facts_pointer_json,
    stored_request,
    stored_source_change,
)
from .server_commit import BaseTree, base_tree, build_commit, publish_ref
from .writer_change import (
    MAX_WRITER_CHANGE_BYTES,
    WriterChange,
    WriterChangeRefused,
    docs_folders_of,
    parse_writer_change,
    writer_change_artifact,
)


class CaptureDraftFn(Protocol):
    def __call__(
        self,
        draft: DraftAttempt,
        *,
        outcome: DraftOutcome,
        refusal: str | None = None,
        failure: str | None = None,
        pull_request_url: str | None = None,
        reviews: Sequence[AuthorReview] = (),
    ) -> None: ...


@frozen
class TwoRepoPublishResult:
    stage: str
    facts_pull_request: WriterPullRequest | None = None
    docs_pull_request: WriterPullRequest | None = None
    refusal: str | None = None


@frozen
class _LoadedArtifacts:
    facts_manifest: FactsChangeManifest
    facts_storage_path: str
    raw_facts: bytes
    verified_sha256: str
    writer_change: WriterChange | None


@frozen
class _PublishBranches:
    product_slug: str
    facts_base_sha: str
    facts_base_branch: str
    facts_head_branch: str
    docs_base_sha: str | None
    docs_head_branch: str | None


@frozen
class _PublishContext:
    run: TaskRunDTO
    team_id: int
    facts_github: GitHubIntegration
    docs_gh: GitHubIntegration
    writer: WriterSettings
    facts_repository: str
    request: DocsRequest
    source_change: SourceChange
    branches: _PublishBranches
    loaded: _LoadedArtifacts
    is_final_attempt: bool
    capture_draft_fn: CaptureDraftFn


def _noop_capture_draft(
    draft: DraftAttempt,
    *,
    outcome: DraftOutcome,
    refusal: str | None = None,
    failure: str | None = None,
    pull_request_url: str | None = None,
    reviews: Sequence[AuthorReview] = (),
) -> None:
    del draft, outcome, refusal, failure, pull_request_url, reviews


def _set_task_state(task_id: UUID, team_id: int, key: str, value: object) -> None:
    tasks_facade.update_task_state_entry(task_id, team_id, key, lambda _cur: (value, None))


def _set_publish_stage(task_id: UUID, team_id: int, stage: str) -> None:
    _set_task_state(task_id, team_id, PUBLISH_STAGE_STATE_KEY, stage)


def _refuse_two_repo(
    draft: DraftAttempt,
    reason: str,
    capture_draft_fn: CaptureDraftFn,
) -> TwoRepoPublishResult:
    _set_publish_stage(draft.task_id, draft.team_id, "refused")
    capture_draft_fn(draft, outcome="refused", refusal=reason)
    refuse_publication(draft.task_id, draft.team_id, draft.task_run_id, reason)
    return TwoRepoPublishResult(stage="refused", refusal=reason)


def _fail_two_repo(
    draft: DraftAttempt,
    reason: str,
    capture_draft_fn: CaptureDraftFn,
) -> TwoRepoPublishResult:
    _set_publish_stage(draft.task_id, draft.team_id, "failed")
    capture_draft_fn(draft, outcome="failed", refusal=reason)
    record_pull_request_failure(draft.task_id, draft.team_id, reason)
    return TwoRepoPublishResult(stage="failed", refusal=reason)


def _read_publish_branches(task_id: UUID, team_id: int, writer: WriterSettings) -> _PublishBranches | None:
    product_slug = str(tasks_facade.read_task_state_entry(task_id, team_id, PRODUCT_SLUG_STATE_KEY) or "")
    facts_base_sha = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_BASE_SHA_STATE_KEY)
    stored_facts_branch = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_BASE_BRANCH_STATE_KEY)
    facts_base_branch = (
        str(stored_facts_branch)
        if isinstance(stored_facts_branch, str) and stored_facts_branch
        else writer.facts_branch
    )
    facts_head_branch = tasks_facade.read_task_state_entry(task_id, team_id, FACTS_HEAD_BRANCH_STATE_KEY)
    docs_base_sha = tasks_facade.read_task_state_entry(task_id, team_id, BASE_SHA_STATE_KEY)
    docs_head_branch = tasks_facade.read_task_state_entry(task_id, team_id, HEAD_BRANCH_STATE_KEY)
    if not product_slug or not isinstance(facts_base_sha, str) or not isinstance(facts_head_branch, str):
        return None
    return _PublishBranches(
        product_slug=product_slug,
        facts_base_sha=facts_base_sha,
        facts_base_branch=facts_base_branch,
        facts_head_branch=facts_head_branch,
        docs_base_sha=docs_base_sha if isinstance(docs_base_sha, str) else None,
        docs_head_branch=docs_head_branch if isinstance(docs_head_branch, str) else None,
    )


def _read_manifest_artifacts(run: TaskRunDTO, team_id: int) -> _LoadedArtifacts | None:
    f_art = facts_change_artifact(run.artifacts)
    if f_art is None:
        return None
    storage_path = str(f_art["storage_path"])
    raw_facts = read_artifact_bytes_bounded(
        run.id,
        run.task_id,
        team_id,
        artifact_entry=f_art,
        storage_path=storage_path,
        max_bytes=facts_limits.MAX_FACTS_CHANGE_BYTES,
        too_large_exc=lambda: FactsChangeRefused("change_too_large"),
    )
    facts_manifest = parse_facts_change(raw_facts)
    verified_sha256 = hashlib.sha256(raw_facts).hexdigest()

    w_art = writer_change_artifact(run.artifacts)
    writer_change: WriterChange | None = None
    if w_art is not None:
        raw_writer = read_artifact_bytes_bounded(
            run.id,
            run.task_id,
            team_id,
            artifact_entry=w_art,
            storage_path=str(w_art["storage_path"]),
            max_bytes=MAX_WRITER_CHANGE_BYTES,
            too_large_exc=lambda: WriterChangeRefused("change_too_large"),
        )
        writer_change = parse_writer_change(raw_writer)
    return _LoadedArtifacts(
        facts_manifest=facts_manifest,
        facts_storage_path=storage_path,
        raw_facts=raw_facts,
        verified_sha256=verified_sha256,
        writer_change=writer_change,
    )


def _safe_yaml_dict(raw_text: str | None) -> dict[object, object] | None:
    if not raw_text:
        return None
    try:
        loaded = yaml.load(raw_text, Loader=YAML_LOADER)
    except yaml.YAMLError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _prefix_from_facts_tree(tree_texts: Mapping[str, str | None], product_slug: str) -> str:
    loaded_codes = _safe_yaml_dict(tree_texts.get(f"facts/data/{product_slug}.codes.yml"))
    if loaded_codes is not None and isinstance(loaded_codes.get("tool"), str):
        return str(loaded_codes["tool"])
    loaded_tool = _safe_yaml_dict(tree_texts.get(f"facts/outline/{product_slug}/tool.yml"))
    tool_obj = loaded_tool.get("tool") if loaded_tool is not None else None
    if isinstance(tool_obj, dict) and isinstance(tool_obj.get("code"), str):
        return str(tool_obj["code"])
    return re.sub(r"[^A-Z0-9]+", "", product_slug.upper()) or "FACT"


def _load_facts_guard_tree(
    facts_github: GitHubIntegration,
    facts_repository: str,
    facts_base_sha: str,
    product_slug: str,
    manifest_paths: frozenset[str],
) -> BaseTree:
    lookup_paths = set(manifest_paths) | {
        f"facts/data/{product_slug}.codes.yml",
        f"facts/data/{product_slug}.docsmap.json",
        f"facts/outline/{product_slug}/tool.yml",
    }
    facts_tree = base_tree(
        facts_github,
        facts_repository,
        facts_base_sha,
        frozenset(lookup_paths),
        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
    )
    parsed_tool = _safe_yaml_dict(facts_tree.texts.get(f"facts/outline/{product_slug}/tool.yml"))
    chapters = parsed_tool.get("chapters") if parsed_tool is not None else None
    if not isinstance(chapters, list) or not chapters:
        return facts_tree
    chapter_paths = {f"facts/outline/{product_slug}/{ch}.yml" for ch in chapters if isinstance(ch, str)}
    if chapter_paths <= lookup_paths:
        return facts_tree
    return base_tree(
        facts_github,
        facts_repository,
        facts_base_sha,
        frozenset(lookup_paths | chapter_paths),
        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
    )


def _check_docs_change(
    writer_change: WriterChange,
    *,
    docs_gh: GitHubIntegration,
    writer: WriterSettings,
    branches: _PublishBranches,
    source_change: SourceChange,
    task_id: UUID,
    team_id: int,
) -> tuple[list[dict], DraftFlags]:
    if branches.docs_base_sha is None or branches.docs_head_branch is None:
        raise WriterChangeRefused("base_not_recorded")
    d_tree = base_tree(
        docs_gh,
        writer.docs_repository,
        branches.docs_base_sha,
        writer_change.paths,
        max_text_bytes=facts_limits.MAX_FACTS_BLOB_BYTES,
    )
    changed_docs = changed_files_for(writer_change, d_tree)
    if changed_docs is None:
        raise WriterChangeRefused("unsafe_base_entry")
    d_folders = docs_folders_of(
        writer,
        tasks_facade.read_task_state_entry(task_id, team_id, DOCS_CONTENT_ROOT_STATE_KEY),
    )
    pub_check = publication_check(
        changed_docs,
        d_folders,
        writer.docs_repository,
        d_tree.texts,
        head_texts(writer_change),
    )
    if pub_check.refusal is not None:
        raise WriterChangeRefused(pub_check.refusal)
    grounding = ground_draft(
        {source_change: source_github(team_id, source_change, writer.docs_repository)},
        changed_docs,
    )
    flags = DraftFlags(
        grounding=grounding,
        extra_pages=extra_pages(changed_docs, d_folders, routed_page_keys(task_id, team_id)),
        companion_flags=pub_check.flags,
        rules_flags=pub_check.rules_flags,
        unrun_enforcers=writer_change.unrun_enforcers,
    )
    return changed_docs, flags


def _enforce_rollout_gates(
    draft: DraftAttempt,
    *,
    team_id: int,
    author_login: str | None,
    is_final_attempt: bool,
    capture_draft_fn: CaptureDraftFn,
) -> TwoRepoPublishResult | None:
    is_opening = open_pull_requests_flag_state(Team.objects.get(id=team_id))
    if is_opening is None:
        raise WriterPullRequestFailed("knowledge writer could not read the open pull requests flag")
    if not is_opening:
        _set_publish_stage(draft.task_id, team_id, "logged")
        capture_draft_fn(draft, outcome="logged")
        record_pull_request_failure(draft.task_id, team_id, OPEN_PULL_REQUESTS_OFF)
        return TwoRepoPublishResult(stage="logged", refusal=OPEN_PULL_REQUESTS_OFF)

    opted_in = author_opt_in_state(author_login)
    if opted_in is None and not is_final_attempt:
        raise WriterPullRequestFailed("knowledge writer could not read the open pull requests authors flag")
    if not opted_in:
        reason = AUTHOR_NOT_OPTED_IN if opted_in is False else AUTHOR_FLAG_UNREADABLE
        _set_publish_stage(draft.task_id, team_id, "logged")
        capture_draft_fn(draft, outcome="logged")
        record_pull_request_failure(draft.task_id, team_id, reason)
        return TwoRepoPublishResult(stage="logged", refusal=reason)

    if github_app_login() is None:
        return _fail_two_repo(draft, "no_github_app_slug", capture_draft_fn)
    return None


def _ensure_facts_pull_request(
    ctx: _PublishContext,
    draft: DraftAttempt,
    *,
    facts_change: WriterChange,
    open_as_draft: bool,
    exceptions: Sequence[StagedException],
) -> WriterPullRequest | TwoRepoPublishResult:
    stored = tasks_facade.read_task_state_entry(draft.task_id, draft.team_id, FACTS_PULL_REQUEST_STATE_KEY)
    if isinstance(stored, dict):
        return pull_request_json.validate_python(stored)

    _set_publish_stage(draft.task_id, draft.team_id, "publishing_facts")
    f_commit = build_commit(
        ctx.facts_github,
        ctx.facts_repository,
        facts_change,
        ctx.branches.facts_base_sha,
        message=f"facts({ctx.branches.product_slug}): update for {ctx.request.source_url}"[:255],
    )
    if not publish_ref(ctx.facts_github, ctx.facts_repository, ctx.branches.facts_head_branch, f_commit):
        return _refuse_two_repo(draft, "branch_moved", ctx.capture_draft_fn)

    f_sections = [
        f"Derived-knowledge update for {ctx.request.source_url}.",
        *exceptions_sections(exceptions),
        link_back_block([ctx.request.source_url]),
    ]
    opened = open_or_adopt_repo_pr(
        ctx.facts_github,
        ctx.facts_repository,
        title=f"facts({ctx.branches.product_slug}): update for {ctx.request.source_url}",
        body="\n\n".join(f_sections),
        head_branch=ctx.branches.facts_head_branch,
        base_branch=ctx.branches.facts_base_branch,
        draft=open_as_draft,
    )
    if isinstance(opened, GitHubStepFailed):
        raise reported_step_failure(opened, draft.team_id, draft.task_run_id)
    _set_task_state(
        draft.task_id,
        draft.team_id,
        FACTS_PULL_REQUEST_STATE_KEY,
        pull_request_json.dump_python(opened, mode="json"),
    )
    return opened


def _store_staged_pointer_if_needed(
    ctx: _PublishContext,
    *,
    run_id: str,
    docs_repository: str,
    docs_pull_request_number: int,
    facts_pull_request_number: int | None,
    facts_head_branch: str | None,
) -> None:
    if not ctx.loaded.facts_manifest.has_staged_mutations:
        return
    pointer = StagedFactsChangePointer(
        storage_path=ctx.loaded.facts_storage_path,
        task_run_id=str(ctx.run.id),
        run_id=validate_safe_run_id(run_id),
        product=ctx.branches.product_slug,
        docs_repository=docs_repository,
        docs_pull_request_number=docs_pull_request_number,
        facts_repository=ctx.facts_repository,
        facts_branch=ctx.branches.facts_base_branch,
        facts_pull_request_number=facts_pull_request_number,
        facts_head_branch=facts_head_branch,
        settled=False,
        verified_sha256=ctx.loaded.verified_sha256,
        facts_base_sha=ctx.branches.facts_base_sha,
        source_repository=ctx.source_change.repository,
        source_commit_sha=ctx.source_change.commit_sha,
        settlement_status="pending",
        settle_error=None,
    )
    _set_task_state(
        ctx.run.task_id,
        ctx.team_id,
        STAGED_FACTS_CHANGE_STATE_KEY,
        staged_facts_pointer_json.dump_python(pointer, mode="json"),
    )


def _cross_link_and_request_reviews(
    ctx: _PublishContext,
    docs_pr: WriterPullRequest,
    facts_pr: WriterPullRequest | None,
) -> AuthorReview:
    if facts_pr is not None:
        patch_companion_link_on_pr(
            ctx.facts_github,
            ctx.facts_repository,
            facts_pr,
            label="Companion docs PR",
            companion_url=docs_pr.url,
        )
        request_author_review(ctx.facts_github, ctx.facts_repository, facts_pr.number, ctx.source_change.author_login)
    docs_review = request_author_review(
        ctx.docs_gh, ctx.writer.docs_repository, docs_pr.number, ctx.source_change.author_login
    )
    if not ctx.is_final_attempt and is_transient_review_failure(docs_review):
        raise WriterPullRequestFailed(
            f"knowledge writer could not request the author's review: {docs_review.status_code}"
        )
    return docs_review


def _publish_companion_docs_pr(
    ctx: _PublishContext,
    docs_flags: DraftFlags,
    facts_pr: WriterPullRequest | None,
    verify_out: VerifyOutput,
    draft: DraftAttempt,
    *,
    run_id: str,
) -> TwoRepoPublishResult:
    assert ctx.loaded.writer_change is not None
    assert ctx.branches.docs_base_sha is not None and ctx.branches.docs_head_branch is not None

    _set_publish_stage(ctx.run.task_id, ctx.team_id, "publishing_docs")
    d_commit = build_commit(
        ctx.docs_gh,
        ctx.writer.docs_repository,
        ctx.loaded.writer_change,
        ctx.branches.docs_base_sha,
        message=f"docs: update for {ctx.request.source_url}"[:255],
    )
    if not publish_ref(ctx.docs_gh, ctx.writer.docs_repository, ctx.branches.docs_head_branch, d_commit):
        _set_publish_stage(ctx.run.task_id, ctx.team_id, "partial_failed")
        ctx.capture_draft_fn(draft, outcome="refused", refusal="branch_moved")
        refuse_publication(ctx.run.task_id, ctx.team_id, ctx.run.id, "branch_moved")
        return TwoRepoPublishResult(stage="partial_failed", facts_pull_request=facts_pr, refusal="branch_moved")

    docs_body = pull_request_body((ctx.request,), docs_flags, extra_sections=exceptions_sections(verify_out.exceptions))
    if facts_pr is not None:
        docs_body = f"{docs_body}\n\n{companion_block('Companion derived-knowledge PR', facts_pr.url)}"
    opened_docs = open_or_adopt_repo_pr(
        ctx.docs_gh,
        ctx.writer.docs_repository,
        title=f"docs: update for {ctx.request.source_url}",
        body=docs_body,
        head_branch=ctx.branches.docs_head_branch,
        draft=not docs_flags.is_ready_for_review,
    )
    if isinstance(opened_docs, GitHubStepFailed):
        raise reported_step_failure(opened_docs, ctx.team_id, ctx.run.id)

    docs_pr = replace(opened_docs, is_review_pending=False)
    _set_task_state(
        ctx.run.task_id, ctx.team_id, PULL_REQUEST_STATE_KEY, pull_request_json.dump_python(docs_pr, mode="json")
    )
    _store_staged_pointer_if_needed(
        ctx,
        run_id=run_id,
        docs_repository=ctx.writer.docs_repository,
        docs_pull_request_number=docs_pr.number,
        facts_pull_request_number=facts_pr.number if facts_pr is not None else None,
        facts_head_branch=facts_pr.head_branch if facts_pr is not None else None,
    )
    _set_publish_stage(ctx.run.task_id, ctx.team_id, "cross_linking")
    docs_review = _cross_link_and_request_reviews(ctx, docs_pr, facts_pr)
    ctx.capture_draft_fn(
        draft, outcome="opened", pull_request_url=docs_pr.url, reviews=(docs_review,) if docs_review is not None else ()
    )
    _set_task_state(ctx.run.task_id, ctx.team_id, PULL_REQUEST_FAILURE_STATE_KEY, None)
    _set_publish_stage(ctx.run.task_id, ctx.team_id, "published")
    return TwoRepoPublishResult(stage="published", facts_pull_request=facts_pr, docs_pull_request=docs_pr)


@frozen
class _ValidatedTwoRepoChanges:
    draft: DraftAttempt
    docs_flags: DraftFlags | None
    verify_output: VerifyOutput
    rebuilt_facts_change: WriterChange | None
    run_id: str


def _resolve_verified_run_id(ctx: _PublishContext, draft: DraftAttempt) -> str:
    expected = tasks_facade.read_task_state_entry(draft.task_id, draft.team_id, FACTS_RUN_ID_STATE_KEY)
    manifest_run_id = ctx.loaded.facts_manifest.run_id
    if isinstance(expected, str) and expected:
        safe_expected = validate_safe_run_id(expected)
        if manifest_run_id != safe_expected:
            raise FactsChangeRefused("run_id_mismatch")
        return safe_expected
    return validate_safe_run_id(manifest_run_id or str(draft.task_run_id))


def _validate_two_repo_changes(
    ctx: _PublishContext,
    draft: DraftAttempt,
) -> _ValidatedTwoRepoChanges:
    _set_publish_stage(draft.task_id, draft.team_id, "verifying")
    run_id = _resolve_verified_run_id(ctx, draft)
    facts_tree = _load_facts_guard_tree(
        ctx.facts_github,
        ctx.facts_repository,
        ctx.branches.facts_base_sha,
        ctx.branches.product_slug,
        ctx.loaded.facts_manifest.paths,
    )
    changed_facts = guard_facts_change(
        ctx.loaded.facts_manifest,
        expected_product=ctx.branches.product_slug,
        product_prefix=_prefix_from_facts_tree(facts_tree.texts, ctx.branches.product_slug),
        tree=facts_tree,
        has_writer_change=ctx.loaded.writer_change is not None,
    )
    docs_flags: DraftFlags | None = None
    changed_docs: list[dict] = []
    if ctx.loaded.writer_change is not None:
        changed_docs, docs_flags = _check_docs_change(
            ctx.loaded.writer_change,
            docs_gh=ctx.docs_gh,
            writer=ctx.writer,
            branches=ctx.branches,
            source_change=ctx.source_change,
            task_id=draft.task_id,
            team_id=draft.team_id,
        )
    verified = verify_two_repo_staged_change(
        raw_facts=ctx.loaded.raw_facts,
        writer_change=ctx.loaded.writer_change,
        facts_github=ctx.facts_github,
        docs_gh=ctx.docs_gh,
        source_gh=source_github(draft.team_id, ctx.source_change, ctx.writer.docs_repository),
        facts_repository=ctx.facts_repository,
        docs_repository=ctx.writer.docs_repository,
        product_slug=ctx.branches.product_slug,
        run_id=run_id,
        facts_base_sha=ctx.branches.facts_base_sha,
        docs_base_sha=ctx.branches.docs_base_sha,
        source_change=ctx.source_change,
        triaged_facts=ctx.request.triaged_facts,
        manifest=ctx.loaded.facts_manifest,
    )
    updated_draft = replace(draft, changed_files=[*changed_docs, *changed_facts], flags=docs_flags)
    return _ValidatedTwoRepoChanges(
        draft=updated_draft,
        docs_flags=docs_flags,
        verify_output=verified.verify_output,
        rebuilt_facts_change=verified.rebuilt_change,
        run_id=run_id,
    )


def _publish_facts_only_pr(
    ctx: _PublishContext,
    validated: _ValidatedTwoRepoChanges,
    draft: DraftAttempt,
) -> TwoRepoPublishResult:
    facts_change = validated.rebuilt_facts_change or WriterChange(written={}, deleted=frozenset(), patches={})
    facts_result = _ensure_facts_pull_request(
        ctx,
        draft,
        facts_change=facts_change,
        open_as_draft=False,
        exceptions=validated.verify_output.exceptions,
    )
    if isinstance(facts_result, TwoRepoPublishResult):
        return facts_result
    _store_staged_pointer_if_needed(
        ctx,
        run_id=validated.run_id,
        docs_repository=ctx.facts_repository,
        docs_pull_request_number=facts_result.number,
        facts_pull_request_number=facts_result.number,
        facts_head_branch=None,
    )
    review = request_author_review(
        ctx.facts_github, ctx.facts_repository, facts_result.number, ctx.source_change.author_login
    )
    ctx.capture_draft_fn(draft, outcome="opened", pull_request_url=facts_result.url, reviews=(review,))
    _set_task_state(ctx.run.task_id, ctx.team_id, PULL_REQUEST_FAILURE_STATE_KEY, None)
    _set_publish_stage(ctx.run.task_id, ctx.team_id, "published")
    return TwoRepoPublishResult(stage="published", facts_pull_request=facts_result)


def publish_two_repo_change(
    run: TaskRunDTO,
    *,
    team_id: int,
    writer: WriterSettings,
    facts_repository: str,
    is_final_attempt: bool = True,
    capture_draft_fn: CaptureDraftFn = _noop_capture_draft,
) -> TwoRepoPublishResult:
    task_id = run.task_id
    request = stored_request(tasks_facade.read_task_state_entry(task_id, team_id, REQUEST_STATE_KEY))
    source_change = stored_source_change(tasks_facade.read_task_state_entry(task_id, team_id, SOURCE_CHANGE_STATE_KEY))
    draft = DraftAttempt(requests=(request,), task_id=task_id, task_run_id=run.id, team_id=team_id)

    branches = _read_publish_branches(task_id, team_id, writer)
    if branches is None:
        return _refuse_two_repo(draft, "base_not_recorded", capture_draft_fn)

    facts_github = docs_github(team_id, facts_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    docs_gh = docs_github(team_id, writer.docs_repository.split("/", 1)[0], priority=Priority.CRITICAL)
    if facts_github is None or docs_gh is None:
        return _fail_two_repo(draft, "no_github_integration", capture_draft_fn)

    _set_publish_stage(task_id, team_id, "queued")
    try:
        loaded = _read_manifest_artifacts(run, team_id)
        if loaded is None:
            return _refuse_two_repo(draft, "no_facts_change", capture_draft_fn)
        ctx = _PublishContext(
            run=run,
            team_id=team_id,
            facts_github=facts_github,
            docs_gh=docs_gh,
            writer=writer,
            facts_repository=facts_repository,
            request=request,
            source_change=source_change,
            branches=branches,
            loaded=loaded,
            is_final_attempt=is_final_attempt,
            capture_draft_fn=capture_draft_fn,
        )
        validated = _validate_two_repo_changes(ctx, draft)
        draft = validated.draft
    except (FactsChangeRefused, WriterChangeRefused) as refused:
        return _refuse_two_repo(draft, refused.reason, capture_draft_fn)

    store_draft_content(draft)
    gated = _enforce_rollout_gates(
        draft,
        team_id=team_id,
        author_login=source_change.author_login,
        is_final_attempt=is_final_attempt,
        capture_draft_fn=capture_draft_fn,
    )
    if gated is not None:
        return gated

    if loaded.writer_change is None or validated.docs_flags is None:
        return _publish_facts_only_pr(ctx, validated, draft)

    facts_pr: WriterPullRequest | None = None
    if validated.rebuilt_facts_change is not None and validated.rebuilt_facts_change.paths:
        facts_result = _ensure_facts_pull_request(
            ctx,
            draft,
            facts_change=validated.rebuilt_facts_change,
            open_as_draft=True,
            exceptions=(),
        )
        if isinstance(facts_result, TwoRepoPublishResult):
            return facts_result
        facts_pr = facts_result

    return _publish_companion_docs_pr(
        ctx, validated.docs_flags, facts_pr, validated.verify_output, draft, run_id=validated.run_id
    )
