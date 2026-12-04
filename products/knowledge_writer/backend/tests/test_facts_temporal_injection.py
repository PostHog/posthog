"""Unit tests for derived-knowledge Temporal launch, batched Judge, SeaweedFS pointers, and two-repo PR settlement."""

from __future__ import annotations

import json
import base64
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from unittest.mock import MagicMock, patch

from posthog.models.integration import GitHubIntegration

from products.knowledge_writer.backend.facade.contracts import AdapterVerdict, DocsRequest, TriagedFactsState
from products.knowledge_writer.backend.facade.enums import DocsChangeKind, DocsRequestSource
from products.knowledge_writer.backend.facade.finished_check_hooks import FinishedDocsCheck
from products.knowledge_writer.backend.logic import facts_launch, facts_publish, facts_settle, intake
from products.knowledge_writer.backend.logic.facts_github import RemoteProductScopes, publish_facts_branch_pull_request
from products.knowledge_writer.backend.logic.facts_guard import FACTS_CHANGE_ARTIFACT_NAME
from products.knowledge_writer.backend.logic.facts_launch import (
    DerivedLaunchConfig,
    build_derived_launch_artifacts,
    run_independent_facts_judge,
)
from products.knowledge_writer.backend.logic.facts_publish import publish_two_repo_change
from products.knowledge_writer.backend.logic.facts_settle import (
    SettleWorkspace,
    settle_derived_pull_request_in_python,
    settle_derived_register_if_staged,
)
from products.knowledge_writer.backend.logic.github_prs import (
    AuthorReview,
    DraftAttempt,
    DraftOutcome,
    WriterPullRequestFailed,
)
from products.knowledge_writer.backend.logic.grounding import GroundingResult
from products.knowledge_writer.backend.logic.product_scope import RegisteredProduct
from products.knowledge_writer.backend.logic.records import (
    BASE_SHA_STATE_KEY,
    FACTS_BASE_BRANCH_STATE_KEY,
    FACTS_BASE_SHA_STATE_KEY,
    FACTS_HEAD_BRANCH_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    StagedFactsChangePointer,
    WriterPullRequest,
    request_json,
    staged_facts_pointer_json,
)
from products.knowledge_writer.backend.logic.routing import PageRouting
from products.knowledge_writer.backend.logic.server_commit import DIRECTORY_MODE, REGULAR_FILE_MODE, BaseEntry, BaseTree
from products.knowledge_writer.backend.logic.writer_change import WRITER_CHANGE_ARTIFACT_NAME, WriterChange
from products.knowledge_writer.backend.settings import WriterSettings
from products.knowledge_writer.backend.temporal import merge_workflow
from products.knowledge_writer.facts_cli import codes as facts_codes
from products.knowledge_writer.facts_cli.codes import load_register
from products.knowledge_writer.facts_cli.schema import (
    FACTS_TRIAGED_STATE_ENV,
    CallerRole,
    CheckAction,
    CheckInput,
    ClaimState,
    FactState,
    FactsWorkspace,
    SettleOutcome,
    VerdictKind,
)
from products.knowledge_writer.facts_cli.tests.conftest import given_workspace
from products.knowledge_writer.merge_check.sources import LandedChange
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO

from .test_facts_guard import append_valid_api_update, base_facts_tree, git_unified_patch, make_manifest_bytes


def _sample_writer_cfg() -> WriterSettings:
    return WriterSettings(
        team_id=2,
        user_id=7,
        docs_repository="acme/docs",
        source_repositories=("acme/app",),
        docs_paths=("contents/docs",),
        facts_repository="acme/register",
        facts_branch="feat/seed",
    )


def test_launch_injects_typed_execution_state_and_skips_bundle_upload() -> None:
    triaged = TriagedFactsState(
        stale_facts=("PROD-API-F-0001",),
        contradicted_claims=("CLM-001",),
        unmapped_files=("src/ingest/new_handler.rs",),
    )
    cfg = DerivedLaunchConfig(
        product_slug="sample-product",
        facts_repository="acme/register",
        facts_base_sha="f" * 40,
        docs_repository="acme/docs",
        docs_base_sha="b" * 40,
        source_repository="acme/app",
        source_commit_sha="3" * 40,
        dedupe_id="knowledge_writer:pull_request:abc123",
        run_id="run-019384a1",
        facts_branch="feat/register-seed",
        triaged_facts=triaged,
    )
    artifacts = build_derived_launch_artifacts(cfg)
    assert not hasattr(artifacts, "bundle_bytes")
    assert artifacts.internal_sandbox_env["FACTS_STAGE"] == "writer"
    assert artifacts.internal_sandbox_env["FACTS_RUN_ID"] == "run-019384a1"
    triaged_payload = json.loads(artifacts.internal_sandbox_env[FACTS_TRIAGED_STATE_ENV])
    assert triaged_payload["contradicted_claims"] == ["CLM-001"]
    assert [s.commit_sha for s in artifacts.clone_specs] == ["b" * 40, "f" * 40, "3" * 40]
    assert artifacts.clone_specs[1].branch == "feat/register-seed"
    assert artifacts.state_entries[FACTS_BASE_BRANCH_STATE_KEY] == "feat/register-seed"
    assert artifacts.extra_run_state["fail_on_any_clone_failure"] is True


def test_independent_judge_batches_register_io_to_single_load_and_save(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    orig = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")
    (ws.source_dir / "src/ingest/validator.rs").write_text(
        orig.replace("!payload.is_empty()", "payload.len() >= 1"),
        encoding="utf-8",
    )
    orig_lim = (ws.source_dir / "src/ingest/limits.rs").read_text(encoding="utf-8")
    (ws.source_dir / "src/ingest/limits.rs").write_text(
        orig_lim.replace("5_000_000", "12_000_000"),
        encoding="utf-8",
    )
    facts_ws = FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"app": ws.source_dir, "docs": ws.docs_dir},
        role=CallerRole.JUDGE,
    )
    with (
        patch.object(facts_launch, "load_register", wraps=facts_codes.load_register, create=True) as spy_load,
        patch.object(facts_launch, "save_register", wraps=facts_codes.save_register, create=True) as spy_save,
    ):
        dec = run_independent_facts_judge(
            workspace=facts_ws,
            check_input=CheckInput(product="sample-product", repo="app", commit="4317d9ad"),
            claim_evaluator=lambda cid, _text: (
                (VerdictKind.CLEAR, "Refactor only.")
                if cid == "CLM-001"
                else (VerdictKind.CONTRADICTED, "Limit doubled.")
            ),
        )
    assert spy_load.call_count == 1
    assert spy_save.call_count == 1
    assert dec.action == CheckAction.TRIAGE
    assert dec.needs_writer is True
    assert dec.llm_calls >= 2
    assert "CLM-002" in dec.triaged_facts.contradicted_claims
    assert "contents/docs/sample-product/overview.mdx" in dec.impacted_pages


def test_writer_pull_request_settlement_runs_in_python(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    staged_path = tmp_path / "facts-change.json"
    staged_path.write_text(
        json.dumps(
            {
                "version": 1,
                "product": "sample-product",
                "run_id": "run-py",
                "source_repository": "acme/app",
                "source_commit_sha": "332cb4ac",
                "branch_outcome": "facts_and_docs",
                "staged": {
                    "proposed": [
                        {
                            "code": "PROD-API-F-0011",
                            "surface": "api",
                            "summary": "New endpoint.",
                            "flag": None,
                            "pins": [],
                        }
                    ],
                    "updating": [],
                    "retired": [],
                    "bindings": [],
                    "contradicted_claims": [],
                },
                "files": [],
            }
        ),
        encoding="utf-8",
    )
    server_ws = FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"app": ws.source_dir},
        role=CallerRole.SERVER,
    )
    out = settle_derived_pull_request_in_python(
        workspace=server_ws,
        product="sample-product",
        run_id="run-py",
        pr_number=200,
        merged=False,
        staged_path=staged_path,
    )
    assert out.outcome == SettleOutcome.CLOSED and out.facts[0].to_state.value == "retired"


def _build_two_repo_run_fixture() -> tuple[TaskRunDTO, dict[str, object], dict[str, bytes]]:
    task_id = UUID("00000000-0000-0000-0000-000000000401")
    run_id = UUID("00000000-0000-0000-0000-000000000402")
    files: list[dict] = []
    append_valid_api_update(files)
    raw_facts = make_manifest_bytes(
        branch_outcome="facts_and_docs",
        files=files,
        staged={"proposed": [{"code": "PROD-API-F-0043"}]},
    )
    doc_base = "# Overview\n\nOld text.\n"
    doc_head = "# Overview\n\nBatch requests support payloads up to 12 MB by default.\n"
    raw_writer = json.dumps(
        {
            "written": {"contents/docs/sample-product/overview.mdx": base64.b64encode(doc_head.encode()).decode()},
            "deleted": [],
            "patches": {"contents/docs/sample-product/overview.mdx": git_unified_patch(doc_base, doc_head)},
        }
    ).encode("utf-8")
    req = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        source_url="https://github.com/acme/app/pull/88",
        evidence="Limit raised.",
        change_kind=DocsChangeKind.UPDATE,
        suggested_page_urls=("https://posthog.com/docs/sample-product/overview",),
        trigger_instructions="",
        dedupe_id="knowledge_writer:pull_request:88",
    )
    state_store: dict[str, object] = {
        REQUEST_STATE_KEY: request_json.dump_python(req, mode="json"),
        SOURCE_CHANGE_STATE_KEY: {"repository": "acme/app", "commit_sha": "3" * 40, "author_login": "dev-author"},
        PRODUCT_SLUG_STATE_KEY: "sample-product",
        FACTS_BASE_SHA_STATE_KEY: "f" * 40,
        FACTS_BASE_BRANCH_STATE_KEY: "feat/seed",
        FACTS_HEAD_BRANCH_STATE_KEY: "knowledge-writer/facts-sample-product-88",
        BASE_SHA_STATE_KEY: "d" * 40,
        HEAD_BRANCH_STATE_KEY: "knowledge-writer/docs-88",
    }
    artifact_blobs = {"s3://facts-change.json": raw_facts, "s3://writer-change.json": raw_writer}
    run = MagicMock(spec=TaskRunDTO)
    run.id = run_id
    run.task_id = task_id
    run.artifacts = [
        {
            "name": FACTS_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://facts-change.json",
            "uploaded_at": "2026-12-02T00:00:00Z",
        },
        {
            "name": WRITER_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://writer-change.json",
            "uploaded_at": "2026-12-02T00:00:01Z",
        },
    ]
    return run, state_store, artifact_blobs


def test_publish_two_repo_change_stores_pointer_only_and_handles_draft_gates() -> None:
    run, state_store, blobs = _build_two_repo_run_fixture()
    writer_cfg = _sample_writer_cfg()
    fake_team = SimpleNamespace(id=2)
    gh = MagicMock(spec=GitHubIntegration)
    gh.create_pull_request.side_effect = [
        {"success": True, "pr_number": 51, "pr_url": "https://github.com/acme/register/pull/51"},
        {"success": True, "pr_number": 52, "pr_url": "https://github.com/acme/docs/pull/52"},
    ]
    gh.request_pull_request_reviews.return_value = {"success": True, "requested_reviewers": ["dev-author"]}
    gh.api_request.return_value = MagicMock(status_code=200, json=MagicMock(return_value={"body": "Initial body"}))

    docs_tree = BaseTree(
        entries={
            "contents": BaseEntry(mode=DIRECTORY_MODE, oid="d1"),
            "contents/docs": BaseEntry(mode=DIRECTORY_MODE, oid="d2"),
            "contents/docs/sample-product": BaseEntry(mode=DIRECTORY_MODE, oid="d3"),
            "contents/docs/sample-product/overview.mdx": BaseEntry(mode=REGULAR_FILE_MODE, oid="f1"),
        },
        texts={"contents/docs/sample-product/overview.mdx": "# Overview\n\nOld text.\n"},
    )
    captured_outcomes: list[str] = []

    def fake_update(_tid: UUID, _team: int, key: str, fn: Callable[[object], tuple[object, None]]) -> None:
        state_store[key], _ = fn(state_store.get(key))

    def capture_draft(
        draft: DraftAttempt,
        *,
        outcome: DraftOutcome,
        refusal: str | None = None,
        failure: str | None = None,
        pull_request_url: str | None = None,
        review: AuthorReview | None = None,
    ) -> None:
        del draft, refusal, failure, pull_request_url, review
        captured_outcomes.append(outcome)

    with (
        patch.object(tasks_facade, "read_task_state_entry", side_effect=lambda _t, _tm, k: state_store.get(k)),
        patch.object(tasks_facade, "update_task_state_entry", side_effect=fake_update),
        patch.object(
            tasks_facade,
            "read_task_run_artifact",
            side_effect=lambda _r, _t, _tm, storage_path: (blobs[storage_path], {}, None),
        ),
        patch.object(facts_publish, "docs_github", return_value=gh, create=True),
        patch.object(facts_publish, "source_github", return_value=gh, create=True),
        patch.object(
            facts_publish,
            "base_tree",
            side_effect=lambda _g, repo, *_a, **_kw: base_facts_tree() if repo == "acme/register" else docs_tree,
            create=True,
        ),
        patch.object(
            facts_publish,
            "ground_draft",
            return_value=GroundingResult(ran=True, unsupported_lines=("Unbacked line",)),
            create=True,
        ),
        patch.object(
            facts_publish,
            "build_commit",
            return_value=SimpleNamespace(sha="c1", tree_sha="t1", base_sha="b1"),
            create=True,
        ),
        patch.object(facts_publish, "publish_ref", return_value=True, create=True),
        patch("posthog.models.team.Team.objects.get", return_value=fake_team),
        patch.object(facts_publish, "github_app_login", return_value="kw-bot[bot]", create=True),
        patch.object(facts_publish, "author_opt_in_state", return_value=True, create=True),
    ):
        with (
            patch.object(facts_publish, "open_pull_requests_flag_state", return_value=None, create=True),
            pytest.raises(WriterPullRequestFailed),
        ):
            publish_two_repo_change(run, team_id=2, writer=writer_cfg, facts_repository="acme/register")

        with patch.object(facts_publish, "open_pull_requests_flag_state", return_value=True, create=True):
            res = publish_two_repo_change(
                run,
                team_id=2,
                writer=writer_cfg,
                facts_repository="acme/register",
                capture_draft_fn=capture_draft,
            )

    assert res.stage == "published"
    assert captured_outcomes == ["opened"]
    assert gh.create_pull_request.call_args_list[0].kwargs["draft"] is True
    assert gh.create_pull_request.call_args_list[1].kwargs["draft"] is True

    raw_pointer = state_store[STAGED_FACTS_CHANGE_STATE_KEY]
    assert isinstance(raw_pointer, dict)
    assert "staged_change_json" not in raw_pointer
    assert "raw_staged_json" not in raw_pointer
    parsed_ptr = staged_facts_pointer_json.validate_python(raw_pointer)
    assert parsed_ptr.storage_path == "s3://facts-change.json"
    assert parsed_ptr.docs_pull_request_number == 52


def test_settle_derived_register_reads_seaweed_pointer_and_opens_pr_not_main_push(tmp_path: Path) -> None:
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")
    ws = given_workspace(tmp_path)
    ws.run_json("check --repo app --commit c2", role="judge")
    ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Validates batch retries.",
            "--pin",
            "app:src/ingest/validator.rs#validate_batch",
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="run-settle-e2e",
    )
    staged_file = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged_file)], role="writer", run_id="run-settle-e2e")
    staged_bytes = staged_file.read_bytes()

    task_id = UUID("00000000-0000-0000-0000-000000000305")
    run_id = UUID("00000000-0000-0000-0000-000000000306")
    pointer = StagedFactsChangePointer(
        storage_path="s3://runs/306/facts-change.json",
        task_run_id=str(run_id),
        run_id="run-settle-e2e",
        product="sample-product",
        docs_repository="acme/docs",
        docs_pull_request_number=305,
        facts_repository="acme/register",
        facts_branch="feat/seed",
        facts_pull_request_number=44,
        facts_head_branch="knowledge-writer/facts-sample-product-abc123",
        settled=False,
    )
    state_store: dict[str, object] = {
        STAGED_FACTS_CHANGE_STATE_KEY: staged_facts_pointer_json.dump_python(pointer, mode="json")
    }
    writer_cfg = _sample_writer_cfg()
    facts_gh = MagicMock(spec=GitHubIntegration)
    facts_gh.api_request.side_effect = [
        MagicMock(status_code=200, json=MagicMock(return_value={"tree": {"sha": "tree-base"}})),
        MagicMock(status_code=201, json=MagicMock(return_value={"sha": "tree-new"})),
        MagicMock(status_code=201, json=MagicMock(return_value={"sha": "commit-settle"})),
        MagicMock(status_code=201, json=MagicMock(return_value={})),
        MagicMock(status_code=204),
    ]
    facts_gh.create_pull_request.return_value = {
        "success": True,
        "pr_number": 99,
        "pr_url": "https://github.com/acme/register/pull/99",
    }

    @contextmanager
    def stub_settle_ws(_gh: GitHubIntegration, repo: str, branch: str, slug: str) -> Iterator[SettleWorkspace]:
        assert (repo, branch, slug) == ("acme/register", "feat/seed", "sample-product")
        yield SettleWorkspace(repo_dir=ws.facts_dir.parent, base_sha="base0001", before_files={})

    def fake_match(**kwargs: object) -> tuple[UUID, dict[str, object]] | None:
        assert kwargs["origin_product"] == tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER
        assert kwargs["key"] == STAGED_FACTS_CHANGE_STATE_KEY
        cur = state_store.get(STAGED_FACTS_CHANGE_STATE_KEY)
        if isinstance(cur, dict) and cur.get("settled") is False:
            return task_id, cur
        return None

    def fake_update(_tid: UUID, _team: int, key: str, updater: Callable[[object], tuple[object, object]]) -> object:
        state_store[key], res = updater(state_store.get(key))
        return res

    with (
        patch("products.knowledge_writer.backend.settings.writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch("posthog.models.team.Team.objects.get", return_value=fake_team),
        patch.object(facts_settle, "docs_github", return_value=facts_gh, create=True),
        patch.object(tasks_facade, "find_owner_origin_task_with_state_match", side_effect=fake_match, create=True),
        patch.object(tasks_facade, "read_task_run_artifact", return_value=(staged_bytes, {}, None)) as spy_read_art,
        patch.object(tasks_facade, "update_task_state_entry", side_effect=fake_update),
    ):
        out = settle_derived_register_if_staged(
            2,
            "acme/docs",
            305,
            merged=True,
            workspace_fn=stub_settle_ws,
            publish_fn=publish_facts_branch_pull_request,
        )
        second = settle_derived_register_if_staged(
            2,
            "acme/docs",
            305,
            merged=True,
            workspace_fn=stub_settle_ws,
            publish_fn=publish_facts_branch_pull_request,
        )

    assert out is not None and out.outcome == SettleOutcome.MERGED
    assert second is None
    spy_read_art.assert_called_once_with(run_id, task_id, 2, storage_path="s3://runs/306/facts-change.json")
    facts_gh.create_pull_request.assert_called_once()
    assert (
        facts_gh.create_pull_request.call_args.kwargs["head_branch"]
        == "knowledge-writer/facts-settle-sample-product-pr305"
    )
    assert all(call.args[0] != "PATCH" for call in facts_gh.api_request.call_args_list)
    reg = load_register(ws.facts_dir, "sample-product")
    assert reg.facts["PROD-API-F-0011"].state == FactState.FRESH
    assert reg.claims["CLM-001"].state in (ClaimState.FRESH, ClaimState.STALE)


def test_derived_merge_precheck_tip_bump_opens_reviewed_pr_and_submits_no_docs(tmp_path: Path) -> None:
    fake_team = SimpleNamespace(id=2)
    ws = given_workspace(tmp_path)
    orig_validator = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")
    bumped_validator = orig_validator + "\n// trailing comment outside symbol\n"
    new_sha = "c" * 40
    writer_cfg = _sample_writer_cfg()
    events: list[str] = []
    published_branches: list[str] = []
    facts_gh = MagicMock(spec=GitHubIntegration)
    source_gh = MagicMock(spec=GitHubIntegration)

    prod = RegisteredProduct(
        slug="sample-product",
        prefix="PROD",
        docs_roots=("contents/docs/sample-product",),
        repo_prefixes={"acme/app": ("src/ingest/",)},
    )

    @contextmanager
    def stub_materialize(
        _gh: GitHubIntegration, repo: str, sha: str, slug: str
    ) -> Iterator[tuple[Path, dict[str, bytes]]]:
        assert (repo, sha, slug) == ("acme/register", "base0001", "sample-product")
        yield ws.facts_dir.parent, {}

    def stub_publish(
        _gh: GitHubIntegration,
        repo: str,
        base_branch: str,
        base_sha: str,
        head_branch: str,
        change: WriterChange,
        *_args: str,
    ) -> WriterPullRequest:
        assert (repo, base_branch, base_sha) == ("acme/register", "feat/seed", "base0001")
        assert "facts/repos.yml" in change.written
        events.append("publish_pr")
        published_branches.append(head_branch)
        return WriterPullRequest(number=61, url="https://github.com/acme/register/pull/61", head_branch=head_branch)

    def stub_submit(_inputs: merge_workflow.MergeCheckInputs, verdict: AdapterVerdict) -> FinishedDocsCheck:
        events.append("submit")
        assert verdict.needs_docs is False
        assert verdict.reason == "derived_facts_tip_bump_only"
        return FinishedDocsCheck(status="no_docs", failure_reason=None, pull_request_url=None, reason=verdict.reason)

    diff_map = {"src/ingest/validator.rs": "@@ -1,4 +1,5 @@\n+// trailing comment outside symbol\n"}
    with (
        patch.object(merge_workflow, "writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch("posthog.models.team.Team.objects.get", return_value=fake_team),
        patch.object(merge_workflow, "docs_github", return_value=facts_gh),
        patch.object(merge_workflow, "read_diff_by_path", return_value=diff_map, create=True),
        patch.object(merge_workflow, "submit_verdict", side_effect=stub_submit),
    ):
        finished = merge_workflow.derived_merge_precheck(
            merge_workflow.MergeCheckInputs(
                commit_sha=new_sha,
                team_id=2,
                repository="acme/app",
                pull_request_number=77,
            ),
            LandedChange(repository="acme/app", after=new_sha, pull_request_number=77),
            source_gh,
            scopes_fn=lambda _g, _r, _b: RemoteProductScopes("base0001", "app", (prod,)),
            materialize_fn=stub_materialize,
            publish_fn=stub_publish,
            source_reader_fn=lambda _g, _r, _c, _p: {"src/ingest/validator.rs": bumped_validator},
        )

    assert finished is not None and finished.status == "no_docs"
    assert events == ["publish_pr", "submit"]
    assert published_branches == [f"knowledge-writer/facts-refresh-sample-product-{new_sha[:12]}"]


def test_derived_merge_precheck_needs_writer_forwards_triaged_facts_to_start_writer(tmp_path: Path) -> None:
    fake_team = SimpleNamespace(id=2)
    ws = given_workspace(tmp_path)
    orig_lim = (ws.source_dir / "src/ingest/limits.rs").read_text(encoding="utf-8")
    doubled_lim = orig_lim.replace("5_000_000", "12_000_000")
    new_sha = "e" * 40
    writer_cfg = _sample_writer_cfg()
    facts_gh = MagicMock(spec=GitHubIntegration)
    source_gh = MagicMock(spec=GitHubIntegration)

    prod = RegisteredProduct(
        slug="sample-product",
        prefix="PROD",
        docs_roots=("contents/docs/sample-product",),
        repo_prefixes={"acme/app": ("src/ingest/",)},
    )
    captured_start_kwargs: dict[str, object] = {}
    captured_requests: list[DocsRequest] = []

    @contextmanager
    def stub_materialize(
        _gh: GitHubIntegration, _repo: str, _sha: str, _slug: str
    ) -> Iterator[tuple[Path, dict[str, bytes]]]:
        yield ws.facts_dir.parent, {}

    def fake_start_writer(request: DocsRequest, *_args: object, **kwargs: object) -> UUID:
        captured_requests.append(request)
        captured_start_kwargs.update(kwargs)
        return UUID("00000000-0000-0000-0000-000000000909")

    diff_map = {
        "src/ingest/limits.rs": "@@ -1 +1 @@\n-pub const MAX_BATCH_BYTES: usize = 5_000_000;\n+pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
    }
    with (
        patch.object(merge_workflow, "writer_settings", return_value=writer_cfg),
        patch.object(intake, "writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch("posthog.models.team.Team.objects.get", return_value=fake_team),
        patch.object(merge_workflow, "docs_github", return_value=facts_gh),
        patch.object(merge_workflow, "read_diff_by_path", return_value=diff_map, create=True),
        patch.object(
            merge_workflow,
            "read_pull_request",
            return_value={"title": "Double batch cap", "user": {"login": "octo-dev"}},
        ),
        patch.object(intake, "is_agent_launch_enabled", return_value=True),
        patch.object(intake, "daily_run_cap_reached", return_value=False),
        patch.object(
            intake,
            "route_request",
            return_value=PageRouting(
                page_urls=("https://posthog.com/docs/sample-product/overview",),
                is_every_page_in_source_repository=False,
            ),
        ),
        patch.object(intake, "docs_base_sha", return_value="d" * 40),
        patch.object(intake, "open_writer_pull_requests", return_value=[]),
        patch.object(intake, "docs_rules_texts", return_value={}),
        patch.object(intake, "source_repository_github", return_value=source_gh),
        patch.object(intake, "source_github", return_value=source_gh),
        patch.object(intake, "read_source_diff", return_value=None),
        patch.object(tasks_facade, "get_task_by_origin_key", return_value=None),
        patch.object(intake, "capture_verdict"),
        patch.object(intake, "start_writer", side_effect=fake_start_writer),
    ):
        finished = merge_workflow.derived_merge_precheck(
            merge_workflow.MergeCheckInputs(
                commit_sha=new_sha,
                team_id=2,
                repository="acme/app",
                pull_request_number=91,
            ),
            LandedChange(repository="acme/app", after=new_sha, pull_request_number=91),
            source_gh,
            scopes_fn=lambda _g, _r, _b: RemoteProductScopes("factsbase91", "app", (prod,)),
            materialize_fn=stub_materialize,
            source_reader_fn=lambda _g, _r, _c, _p: {"src/ingest/limits.rs": doubled_lim},
            claim_evaluator=lambda _cid, _text: (VerdictKind.CONTRADICTED, "Batch limit changed."),
        )

    assert finished is not None and finished.status == "started"
    assert finished.reason == "derived_facts_triage"
    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req.product_slug == "sample-product"
    assert req.facts_base_sha == "factsbase91"
    assert req.facts_branch == "feat/seed"
    assert req.triaged_facts is not None
    assert "CLM-002" in req.triaged_facts.contradicted_claims
    assert captured_start_kwargs["product_slug"] == "sample-product"
    assert captured_start_kwargs["facts_base_sha"] == "factsbase91"
    assert captured_start_kwargs["facts_branch"] == "feat/seed"
