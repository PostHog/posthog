"""Unit and Temporal E2E tests for derived-knowledge injection, server verification, spillover, and PR settlement."""

from __future__ import annotations

import os
import json
import base64
import asyncio
import hashlib
import subprocess
import dataclasses
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote
from uuid import UUID, uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.test import override_settings

import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models.integration import GitHubIntegration, Integration

from products.knowledge_writer.backend.facade.contracts import AdapterVerdict, DocsRequest, TriagedFactsState
from products.knowledge_writer.backend.facade.enums import DocsChangeKind, DocsRequestSource
from products.knowledge_writer.backend.facade.finished_check_hooks import FinishedDocsCheck
from products.knowledge_writer.backend.feature_flags import FACTS_WRITES_FLAG
from products.knowledge_writer.backend.logic import (
    facts_launch,
    facts_limits,
    facts_publish,
    facts_settle,
    facts_verify,
    intake,
    pull_requests,
)
from products.knowledge_writer.backend.logic.facts_github import RemoteProductScopes, publish_facts_branch_pull_request
from products.knowledge_writer.backend.logic.facts_guard import FACTS_CHANGE_ARTIFACT_NAME, FactsChangeRefused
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
from products.knowledge_writer.backend.logic.facts_verify import VerifiedFactsChange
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
    FACTS_RUN_ID_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    PUBLISH_STAGE_STATE_KEY,
    PULL_REQUEST_FAILURE_STATE_KEY,
    REQUEST_STATE_KEY,
    SOURCE_CHANGE_STATE_KEY,
    STAGED_FACTS_CHANGE_STATE_KEY,
    StagedFactsChangePointer,
    WriterPullRequest,
    request_json,
    source_change_of,
    staged_facts_pointer_json,
)
from products.knowledge_writer.backend.logic.routing import PageRouting
from products.knowledge_writer.backend.logic.server_commit import DIRECTORY_MODE, REGULAR_FILE_MODE, BaseEntry, BaseTree
from products.knowledge_writer.backend.logic.writer_change import WRITER_CHANGE_ARTIFACT_NAME, WriterChange
from products.knowledge_writer.backend.settings import WriterSettings
from products.knowledge_writer.backend.temporal import merge_workflow
from products.knowledge_writer.backend.temporal.client import signal_pull_request_closed_workflow
from products.knowledge_writer.backend.temporal.merge_workflow import (
    MergeCheckInputs,
    MergeCheckWorkflow,
    run_merge_check_activity,
    tell_docs_check_waiters_activity,
)
from products.knowledge_writer.backend.temporal.publish_workflow import (
    PublishInputs,
    PublishWorkflow,
    publish_docs_pull_request_activity,
    settle_publication_activity,
)
from products.knowledge_writer.backend.temporal.pull_request_workflow import (
    WriterPullRequestWorkflow,
    pull_request_workflow_id,
    settle_pull_request_activity,
)
from products.knowledge_writer.facts_cli import codes as facts_codes
from products.knowledge_writer.facts_cli.cli import build_parser, resolve_workspace, run_cli
from products.knowledge_writer.facts_cli.codes import load_recorded_exceptions, load_register
from products.knowledge_writer.facts_cli.schema import (
    FACTS_DIFF_ENV,
    FACTS_DOCS_BASE_ENV,
    FACTS_PRODUCT_ENV,
    FACTS_REPO_DIR_ENV,
    FACTS_RUN_ID_ENV,
    FACTS_STAGE_ENV,
    FACTS_TRIAGED_STATE_ENV,
    SOURCE_REPO_DIR_ENV,
    CallerRole,
    CheckAction,
    CheckInput,
    ClaimState,
    FactState,
    FactsWorkspace,
    SettleOutcome,
    VerdictKind,
    VerifyOutput,
)
from products.knowledge_writer.facts_cli.staged import load_staged_change
from products.knowledge_writer.facts_cli.tests.conftest import (
    SampleWorkspace,
    given_workspace,
    make_fact_row,
    make_piece,
)
from products.knowledge_writer.merge_check.sources import LandedChange
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import TaskRunDTO
from products.tasks.backend.models import Task, TaskRun

from .test_facts_guard import append_valid_api_update, base_facts_tree, git_unified_patch, make_manifest_bytes

DOCS_NAV_BASE = (
    "export default [\n"
    "  { name: 'Sample product', url: '/docs/sample-product/overview' },\n"
    "  { name: 'Billing', url: '/docs/billing/overview' },\n"
    "  { name: 'Alerts', url: '/docs/alerts/overview' },\n"
    "  { name: 'Pricing', url: '/pricing' },\n"
    "  { name: 'Changelog', url: '/changelog' },\n"
    "]\n"
)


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
    assert artifacts.internal_sandbox_env[FACTS_STAGE_ENV] == "writer"
    assert artifacts.internal_sandbox_env["FACTS_RUN_ID"] == "run-019384a1"
    assert artifacts.state_entries[FACTS_RUN_ID_STATE_KEY] == "run-019384a1"
    assert artifacts.internal_sandbox_env[FACTS_DOCS_BASE_ENV] == "b" * 40
    assert artifacts.internal_sandbox_env[SOURCE_REPO_DIR_ENV] == "/tmp/workspace/repos/acme/app"
    assert "SOURCE_REPO_DIR" in artifacts.prompt_section
    assert "final source of truth" in artifacts.prompt_section
    assert "FACTS_STAGE=writer" in artifacts.prompt_section
    assert "--pin <repo>:<path>#<symbol>" in artifacts.prompt_section
    assert artifacts.triaged_facts_spill_bytes is None
    triaged_payload = json.loads(artifacts.internal_sandbox_env[FACTS_TRIAGED_STATE_ENV])
    assert triaged_payload["contradicted_claims"] == ["CLM-001"]
    assert [s.commit_sha for s in artifacts.clone_specs] == ["b" * 40, "f" * 40, "3" * 40]
    assert artifacts.clone_specs[1].branch == "feat/register-seed"
    assert artifacts.state_entries[FACTS_BASE_BRANCH_STATE_KEY] == "feat/register-seed"
    assert artifacts.extra_run_state["fail_on_any_clone_failure"] is True

    reader = build_derived_launch_artifacts(dataclasses.replace(cfg, facts_writes=False))
    assert reader.state_entries == {}
    assert artifacts.internal_sandbox_env[FACTS_STAGE_ENV] == "writer"
    assert FACTS_STAGE_ENV not in reader.internal_sandbox_env
    assert "FACTS_STAGE" not in reader.prompt_section
    assert "`facts query` and `facts impact`" in reader.prompt_section
    assert not any(command in reader.prompt_section for command in ("facts bind", "facts export", "--pin"))
    assert reader.clone_specs == artifacts.clone_specs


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
        patch.object(facts_launch, "load_register", wraps=facts_codes.load_register) as spy_load,
        patch.object(facts_launch, "save_register", wraps=facts_codes.save_register) as spy_save,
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
    before_api = (ws.facts_dir / "facts/sample-product/api.jsonl").read_bytes()
    out = settle_derived_pull_request_in_python(
        workspace=server_ws,
        product="sample-product",
        run_id="run-py",
        pr_number=200,
        merged=False,
        staged_path=staged_path,
    )
    assert out.outcome == SettleOutcome.CLOSED
    assert out.facts == ()
    assert (ws.facts_dir / "facts/sample-product/api.jsonl").read_bytes() == before_api
    codes_data = yaml.safe_load((ws.facts_dir / "data/sample-product.codes.yml").read_text(encoding="utf-8"))
    assert codes_data["settledRuns"]["run-py"]["outcome"] == "closed"
    assert codes_data["settledRuns"]["run-py"]["pr"] == 200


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

    def _capture_outcome(
        draft: DraftAttempt,
        *,
        outcome: DraftOutcome,
        refusal: str | None = None,
        failure: str | None = None,
        pull_request_url: str | None = None,
        reviews: Sequence[AuthorReview] = (),
    ) -> None:
        del draft, refusal, failure, pull_request_url, reviews
        captured_outcomes.append(outcome)

    def fake_update(_tid: UUID, _team: int, key: str, fn: Callable[[object], tuple[object, None]]) -> None:
        state_store[key], _ = fn(state_store.get(key))

    rebuilt_preview = WriterChange(
        written={"facts/facts/sample-product/api.jsonl": b'{"fact_code":"PROD-API-F-0042"}\n'},
        deleted=frozenset(),
        patches={},
    )
    with (
        patch("posthog.storage.object_storage.head_object", return_value=None),
        patch.object(tasks_facade, "read_task_state_entry", side_effect=lambda _t, _tm, k: state_store.get(k)),
        patch.object(tasks_facade, "update_task_state_entry", side_effect=fake_update),
        patch.object(
            tasks_facade,
            "read_task_run_artifact",
            side_effect=lambda _r, _t, _tm, storage_path: (blobs[storage_path], {}, None),
        ),
        patch.object(facts_publish, "docs_github", return_value=gh),
        patch.object(facts_publish, "source_github", return_value=gh),
        patch.object(
            facts_publish,
            "verify_two_repo_staged_change",
            return_value=VerifiedFactsChange(
                verify_output=VerifyOutput(run_id="run-77", ok=True, exceptions=()),
                rebuilt_change=rebuilt_preview,
            ),
        ),
        patch.object(
            facts_publish,
            "base_tree",
            side_effect=lambda _g, repo, *_a, **_kw: base_facts_tree() if repo == "acme/register" else docs_tree,
        ),
        patch.object(
            facts_publish,
            "ground_draft",
            return_value=GroundingResult(ran=True, unsupported_lines=("Unbacked line",)),
        ),
        patch.object(
            facts_publish, "build_commit", return_value=SimpleNamespace(sha="c1", tree_sha="t1", base_sha="b1")
        ),
        patch.object(facts_publish, "publish_ref", return_value=True),
        patch.object(facts_publish.Team.objects, "get", return_value=fake_team),
        patch.object(facts_publish, "github_app_login", return_value="kw-bot[bot]"),
        patch.object(facts_publish, "author_opt_in_state", return_value=True),
    ):
        with (
            patch.object(facts_publish, "open_pull_requests_flag_state", return_value=None),
            pytest.raises(WriterPullRequestFailed),
        ):
            publish_two_repo_change(run, team_id=2, writer=writer_cfg, facts_repository="acme/register")

        with patch.object(facts_publish, "open_pull_requests_flag_state", return_value=True):
            res = publish_two_repo_change(
                run,
                team_id=2,
                writer=writer_cfg,
                facts_repository="acme/register",
                capture_draft_fn=_capture_outcome,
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
    assert parsed_ptr.verified_sha256 == hashlib.sha256(blobs["s3://facts-change.json"]).hexdigest()
    assert parsed_ptr.settlement_status == "pending"


def test_settle_derived_register_reads_seaweed_pointer_and_opens_pr_not_main_push(tmp_path: Path) -> None:
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")
    ws = given_workspace(tmp_path)
    orig_val = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")
    new_val = orig_val + "\npub fn retry_batch() -> usize { 3 }\n"
    (ws.source_dir / "src/ingest/validator.rs").write_text(new_val, encoding="utf-8")
    diff_file = tmp_path / "src.patch"
    diff_file.write_text(
        "diff --git a/src/ingest/validator.rs b/src/ingest/validator.rs\n"
        "--- a/src/ingest/validator.rs\n"
        "+++ b/src/ingest/validator.rs\n" + git_unified_patch(orig_val, new_val),
        encoding="utf-8",
    )
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(diff_file)], role="judge")
    ws.run_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Validates batch retries.",
            "--pin",
            "app:src/ingest/validator.rs#retry_batch",
            "--quote",
            "pub fn retry_batch() -> usize { 3 }",
            "--diff",
            str(diff_file),
        ],
        role="writer",
        run_id="run-settle-e2e",
    )
    staged_file = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged_file), "--diff", str(diff_file)], role="writer", run_id="run-settle-e2e")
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
        verified_sha256=hashlib.sha256(staged_bytes).hexdigest(),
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
        patch("posthog.storage.object_storage.head_object", return_value={"ContentLength": len(staged_bytes)}),
        patch("products.knowledge_writer.backend.settings.writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch.object(facts_settle.Team.objects, "get", return_value=fake_team),
        patch.object(facts_settle, "docs_github", return_value=facts_gh),
        patch.object(tasks_facade, "find_owner_origin_task_with_state_match", side_effect=fake_match),
        patch.object(tasks_facade, "read_task_run_artifact", return_value=(staged_bytes, {}, None)) as spy_read_art,
        patch.object(tasks_facade, "update_task_state_entry", side_effect=fake_update),
    ):
        out = settle_derived_register_if_staged(
            2,
            "acme/docs",
            305,
            merged=False,
            workspace_fn=stub_settle_ws,
            publish_fn=publish_facts_branch_pull_request,
        )
        second = settle_derived_register_if_staged(
            2,
            "acme/docs",
            305,
            merged=False,
            workspace_fn=stub_settle_ws,
            publish_fn=publish_facts_branch_pull_request,
        )

    assert out is not None and out.outcome == SettleOutcome.CLOSED
    assert second is None
    spy_read_art.assert_called_once_with(run_id, task_id, 2, storage_path="s3://runs/306/facts-change.json")
    facts_gh.create_pull_request.assert_called_once()
    assert (
        facts_gh.create_pull_request.call_args.kwargs["head_branch"]
        == "knowledge-writer/facts-settle-sample-product-pr305"
    )
    assert all(call.args[0] != "PATCH" for call in facts_gh.api_request.call_args_list)
    updated_ptr = staged_facts_pointer_json.validate_python(state_store[STAGED_FACTS_CHANGE_STATE_KEY])
    assert updated_ptr.settled is True
    assert updated_ptr.settlement_status == "closed"


@contextmanager
def _launched_facts_run(
    facts_writes_state: bool | None, publish_stage: str | None = "queued"
) -> Iterator[SimpleNamespace]:
    task_run_id, task_id = uuid4(), uuid4()
    run = SimpleNamespace(
        id=task_run_id, task_id=task_id, task_origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER
    )
    stored_state = {
        PRODUCT_SLUG_STATE_KEY: "sample-product",
        PUBLISH_STAGE_STATE_KEY: publish_stage,
        FACTS_HEAD_BRANCH_STATE_KEY: "knowledge-writer/facts-x",
    }
    pointer = SimpleNamespace(facts_repository="acme/register", facts_head_branch="knowledge-writer/facts-x")
    facts_gh = MagicMock(spec=GitHubIntegration)
    with (
        patch("products.knowledge_writer.backend.settings.writer_settings", return_value=_sample_writer_cfg()),
        patch(
            "products.knowledge_writer.backend.feature_flags.team_flag_state",
            side_effect=lambda flag, _team: facts_writes_state if flag == FACTS_WRITES_FLAG else True,
        ),
        patch.object(pull_requests.Team.objects, "get", return_value=SimpleNamespace(id=2)),
        patch.object(facts_settle.Team.objects, "get", return_value=SimpleNamespace(id=2)),
        patch.object(tasks_facade, "get_task_run", return_value=run),
        patch.object(tasks_facade, "read_task_state_entry", side_effect=lambda _t, _team, key: stored_state.get(key)),
        patch.object(pull_requests, "_publish_derived_run") as derived_publish,
        patch.object(pull_requests, "publish_change", return_value=None) as docs_only_publish,
        patch.object(
            facts_settle, "find_pending_derived_run", return_value=SimpleNamespace(task_id=task_id, pointer=pointer)
        ),
        patch.object(facts_settle, "docs_github", return_value=facts_gh),
        patch.object(pull_requests, "docs_github", return_value=facts_gh),
        patch.object(pull_requests, "delete_stale_facts_branch") as withdraw_branch,
        patch.object(facts_settle, "transition_staged_pointer") as transition,
        patch.object(facts_settle, "delete_stale_facts_branch") as delete_branch,
        patch.object(facts_settle, "_execute_settle_in_workspace") as settle_register,
    ):
        yield SimpleNamespace(
            task_run_id=task_run_id,
            task_id=task_id,
            facts_gh=facts_gh,
            derived_publish=derived_publish,
            docs_only_publish=docs_only_publish,
            transition=transition,
            delete_branch=delete_branch,
            withdraw_branch=withdraw_branch,
            settle_register=settle_register,
        )


@pytest.mark.parametrize("publish_stage", [None, "queued", "publishing_facts", "failed"])
def test_facts_writes_flag_off_publishes_docs_only_and_aborts_the_staged_register_change(
    publish_stage: str | None,
) -> None:
    with _launched_facts_run(facts_writes_state=False, publish_stage=publish_stage) as launched:
        pull_requests.open_pull_request_for_run(launched.task_run_id, team_id=2)
        settled = facts_settle.settle_derived_register_if_staged(2, "acme/docs", 305, merged=True)

    launched.derived_publish.assert_not_called()
    launched.docs_only_publish.assert_called_once()
    launched.withdraw_branch.assert_called_once_with(launched.facts_gh, "acme/register", "knowledge-writer/facts-x")
    assert settled is None
    launched.settle_register.assert_not_called()
    launched.transition.assert_called_once_with(launched.task_id, 2, status="aborted", error="facts_writes_disabled")
    launched.delete_branch.assert_called_once_with(launched.facts_gh, "acme/register", "knowledge-writer/facts-x")


def test_facts_writes_flag_off_retries_publish_and_settle_when_the_facts_branch_cannot_be_withdrawn() -> None:
    with _launched_facts_run(facts_writes_state=False, publish_stage="publishing_facts") as launched:
        launched.withdraw_branch.return_value = False
        launched.delete_branch.return_value = False
        with pytest.raises(WriterPullRequestFailed):
            pull_requests.open_pull_request_for_run(launched.task_run_id, team_id=2)
        with pytest.raises(WriterPullRequestFailed):
            facts_settle.settle_derived_register_if_staged(2, "acme/docs", 305, merged=True)

    launched.docs_only_publish.assert_not_called()
    launched.derived_publish.assert_not_called()
    launched.transition.assert_not_called()


def test_facts_writes_flag_off_keeps_an_already_published_facts_run_on_the_derived_publisher() -> None:
    with _launched_facts_run(facts_writes_state=False, publish_stage="published") as launched:
        pull_requests.open_pull_request_for_run(launched.task_run_id, team_id=2)

    launched.derived_publish.assert_called_once()
    launched.withdraw_branch.assert_not_called()
    launched.docs_only_publish.assert_not_called()


def test_unreadable_facts_writes_flag_retries_publish_and_settle() -> None:
    with _launched_facts_run(facts_writes_state=None) as launched:
        with pytest.raises(WriterPullRequestFailed):
            pull_requests.open_pull_request_for_run(launched.task_run_id, team_id=2)
        with pytest.raises(WriterPullRequestFailed):
            facts_settle.settle_derived_register_if_staged(2, "acme/docs", 305, merged=True)

    launched.derived_publish.assert_not_called()
    launched.docs_only_publish.assert_not_called()
    launched.transition.assert_not_called()


@pytest.mark.parametrize("facts_writes_enabled", [True, False])
def test_derived_merge_precheck_tip_bump_opens_reviewed_pr_and_submits_no_docs(
    tmp_path: Path, facts_writes_enabled: bool
) -> None:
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
        patch(
            "products.knowledge_writer.backend.feature_flags.team_flag_state",
            side_effect=lambda flag, _team: facts_writes_enabled or flag != FACTS_WRITES_FLAG,
        ),
        patch.object(merge_workflow.Team.objects, "get", return_value=fake_team),
        patch.object(merge_workflow, "docs_github", return_value=facts_gh),
        patch.object(merge_workflow, "read_diff_by_path", return_value=diff_map),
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
            scopes_fn=lambda _g, _r, _b: RemoteProductScopes(
                facts_base_sha="base0001", repo_key="app", products=(prod,)
            ),
            materialize_fn=stub_materialize,
            publish_fn=stub_publish,
            source_reader_fn=lambda _g, _r, _c, _p: {"src/ingest/validator.rs": bumped_validator},
        )

    assert finished is not None and finished.status == "no_docs"
    if not facts_writes_enabled:
        assert events == ["submit"]
        return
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
    queued: list[DocsRequest] = []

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
        patch.object(merge_workflow.Team.objects, "get", return_value=fake_team),
        patch.object(intake.Team.objects, "get", return_value=fake_team),
        patch.object(merge_workflow, "docs_github", return_value=facts_gh),
        patch.object(merge_workflow, "read_diff_by_path", return_value=diff_map),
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
        patch.object(
            intake, "read_facts_source_diff", return_value="diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        ),
        patch.multiple(
            intake,
            request_task_ids=MagicMock(return_value=set()),
            open_docs_pull_requests=MagicMock(return_value=[]),
            stacked_task_ids_by_pull_request=MagicMock(return_value={}),
            in_flight_task_ids=MagicMock(return_value=set()),
            docs_rules_texts=MagicMock(return_value={}),
            source_repository_github=MagicMock(return_value=source_gh),
            source_github=MagicMock(return_value=source_gh),
            read_source_diffs=MagicMock(return_value=None),
            source_github_by_change=MagicMock(
                side_effect=lambda _team_id, requests, _repository: {source_change_of(r): None for r in requests}
            ),
        ),
        patch.object(intake, "capture_verdict"),
        patch.object(intake, "start_writer", side_effect=fake_start_writer),
        patch.object(merge_workflow, "enqueue_docs_request", side_effect=lambda request, **_: queued.append(request)),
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
            scopes_fn=lambda _g, _r, _b: RemoteProductScopes(
                facts_base_sha="factsbase91", repo_key="app", products=(prod,)
            ),
            materialize_fn=stub_materialize,
            source_reader_fn=lambda _g, _r, _c, _p: {"src/ingest/limits.rs": doubled_lim},
            claim_evaluator=lambda _cid, _text: (VerdictKind.CONTRADICTED, "Batch limit changed."),
        )
        assert finished is not None and finished.status == "queued"
        assert len(queued) == 1
        launched = intake.launch_request(queued[0], writer_cfg, team_id=2)

    assert launched.status == "started"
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
    assert captured_start_kwargs["facts_source_diff"] is not None


# ---------------------------------------------------------------------------
# Reusable fake three-repo GitHub + fake SeaweedFS harness for Temporal E2E
# ---------------------------------------------------------------------------


def _json_resp(status: int, payload: object = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.text = text if text else (json.dumps(payload) if payload is not None else "")
    resp.json.return_value = payload
    resp.raise_for_status = MagicMock()
    return resp


class FakeSeaweedStorage:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def write(self, key: str, content: str | bytes, *_args: object, **_kwargs: object) -> None:
        self.blobs[key] = content.encode("utf-8") if isinstance(content, str) else bytes(content)

    def tag(self, _key: str, _tags: Mapping[str, str]) -> None:
        return None

    def head_object(self, file_key: str, bucket: str | None = None) -> dict[str, int] | None:
        del bucket
        raw = self.blobs.get(file_key)
        return {"ContentLength": len(raw)} if raw is not None else None

    def read_bytes(self, key: str, *, missing_ok: bool = False) -> bytes | None:
        del missing_ok
        return self.blobs.get(key)

    def read(self, key: str, *, missing_ok: bool = False) -> str | None:
        del missing_ok
        raw = self.blobs.get(key)
        return raw.decode("utf-8") if raw is not None else None

    def attach_output_artifact(self, task_run: TaskRun, name: str, content: bytes) -> str:
        storage_path = f"knowledge_writer/test_outputs/{task_run.id}/{name}"
        self.blobs[storage_path] = content
        artifacts = [a for a in (task_run.artifacts or []) if not (isinstance(a, dict) and a.get("name") == name)]
        artifacts.append(
            {
                "id": f"art-{name}",
                "name": name,
                "type": "output",
                "source": "agent_output",
                "storage_path": storage_path,
                "size_bytes": len(content),
                "uploaded_at": "2026-12-03T00:05:00Z",
            }
        )
        task_run.artifacts = artifacts
        task_run.save(update_fields=["artifacts"])
        return storage_path


class FakeThreeRepoGitHub:
    def __init__(self) -> None:
        self.commits: dict[tuple[str, str], dict[str, str]] = {}
        self.commit_tree: dict[tuple[str, str], str] = {}
        self.commit_parents: dict[tuple[str, str], list[str]] = {}
        self.trees: dict[tuple[str, str], dict[str, str]] = {}
        self.blobs: dict[tuple[str, str], str] = {}
        self.branches: dict[tuple[str, str], str] = {}
        self.default_branch: dict[str, str] = {"acme/docs": "main", "acme/app": "main", "acme/register": "feat/seed"}
        self.diffs: dict[tuple[str, str], str] = {}
        self.prs: dict[tuple[str, int], dict[str, Any]] = {}
        self.next_pr: dict[str, int] = {}
        self.deleted_branches: list[tuple[str, str]] = []
        self._seq = 0

    def _norm(self, repo: str) -> str:
        return repo.lower()

    def _new_sha(self, prefix: str) -> str:
        self._seq += 1
        return hashlib.sha1(f"{prefix}-{self._seq}".encode()).hexdigest()

    def seed_commit(
        self,
        repo: str,
        sha: str,
        files: Mapping[str, str],
        *,
        branch: str | None = None,
        diff_text: str | None = None,
        parent: str | None = None,
    ) -> None:
        nrepo = self._norm(repo)
        tree_sha = f"tree-{sha}"
        copied = dict(files)
        self.commits[(nrepo, sha)] = copied
        self.commit_tree[(nrepo, sha)] = tree_sha
        self.commit_parents[(nrepo, sha)] = [parent] if parent else []
        self.trees[(nrepo, tree_sha)] = copied
        if branch is not None:
            self.branches[(nrepo, branch)] = sha
        if diff_text is not None:
            self.diffs[(nrepo, sha)] = diff_text

    def seed_pr(
        self,
        repo: str,
        number: int,
        *,
        title: str,
        head_branch: str,
        base_branch: str = "main",
        author_login: str = "dev-author",
        state: str = "closed",
        merged: bool = True,
        merge_commit_sha: str | None = None,
    ) -> dict[str, Any]:
        nrepo = self._norm(repo)
        pr: dict[str, Any] = {
            "number": number,
            "html_url": f"https://github.com/{repo}/pull/{number}",
            "title": title,
            "body": "",
            "state": state,
            "merged": merged,
            "merged_at": "2026-12-03T00:00:00Z" if merged else None,
            "merge_commit_sha": merge_commit_sha,
            "created_at": "2026-12-02T23:00:00Z",
            "closed_at": "2026-12-03T00:00:00Z" if state == "closed" else None,
            "draft": False,
            "user": {"login": author_login, "type": "User"},
            "head": {"ref": head_branch, "repo": {"full_name": repo}},
            "base": {"ref": base_branch, "repo": {"full_name": repo, "default_branch": base_branch}},
        }
        self.prs[(nrepo, number)] = pr
        self.next_pr[nrepo] = max(self.next_pr.get(nrepo, 0), number)
        return pr

    def mark_pr_merged(self, repo: str, number: int, *, merge_commit_sha: str, merged_files: Mapping[str, str]) -> None:
        nrepo = self._norm(repo)
        pr = self.prs[(nrepo, number)]
        self.seed_commit(repo, merge_commit_sha, merged_files, branch=self.default_branch.get(nrepo, "main"))
        pr.update(
            {
                "state": "closed",
                "merged": True,
                "merged_at": "2026-12-03T02:00:00Z",
                "closed_at": "2026-12-03T02:00:00Z",
                "merge_commit_sha": merge_commit_sha,
            }
        )

    def mark_pr_closed(self, repo: str, number: int) -> None:
        nrepo = self._norm(repo)
        pr = self.prs[(nrepo, number)]
        pr.update({"state": "closed", "merged": False, "merged_at": None, "closed_at": "2026-12-03T02:00:00Z"})

    def branch_files(self, repo: str, branch: str) -> dict[str, str]:
        nrepo = self._norm(repo)
        sha = self.branches[(nrepo, branch)]
        return dict(self.commits[(nrepo, sha)])

    def _handle_graphql_objects(self, variables: Mapping[str, str]) -> dict[str, object]:
        nrepo = self._norm(f"{variables['owner']}/{variables['name']}")
        repo_data: dict[str, object] = {}
        for alias, expr in variables.items():
            if alias in ("owner", "name"):
                continue
            sha, target = expr.split(":", 1)
            files = self.commits.get((nrepo, sha), {})
            if alias.startswith("d"):
                prefix = f"{target.strip('/')}/" if target.strip("/") else ""
                entries: dict[str, int] = {}
                for path in files:
                    if not path.startswith(prefix):
                        continue
                    rem = path[len(prefix) :]
                    if "/" in rem:
                        entries[rem.split("/", 1)[0]] = DIRECTORY_MODE
                    elif rem:
                        entries[rem] = REGULAR_FILE_MODE
                repo_data[alias] = {
                    "entries": [{"name": k, "mode": m, "oid": f"oid-{k}"} for k, m in sorted(entries.items())]
                }
            else:
                text = files.get(target)
                repo_data[alias] = (
                    {
                        "oid": f"blob-{hashlib.sha1(text.encode()).hexdigest()[:12]}",
                        "byteSize": len(text.encode("utf-8")),
                        "text": text,
                        "isBinary": False,
                        "isTruncated": False,
                    }
                    if text is not None
                    else None
                )
        return {"data": {"repository": repo_data}}

    def gh_graphql(
        self,
        _gh: GitHubIntegration,
        _query: str,
        variables: Mapping[str, str],
        **_kwargs: object,
    ) -> dict[str, object]:
        nrepo = self._norm(f"{variables['owner']}/{variables['name']}")
        if "files" in variables:
            return {"repository": self._open_pull_requests_listing(nrepo)}
        if "ref" in variables:
            branch = str(variables["ref"]).removeprefix("refs/heads/")
            sha = self.branches.get((nrepo, branch))
            return {"repository": {"ref": {"target": {"oid": sha}}} if sha else None}
        branch = self.default_branch.get(nrepo, "main")
        sha = self.branches.get((nrepo, branch))
        return {"repository": {"defaultBranchRef": {"target": {"oid": sha}}} if sha else None}

    def _open_pull_requests_listing(self, nrepo: str) -> dict[str, Any]:
        nodes = [
            {
                "number": pr["number"],
                "url": pr["html_url"],
                "body": pr["body"],
                "headRefName": pr["head"]["ref"],
                "headRefOid": self.branches.get((nrepo, pr["head"]["ref"])),
                "baseRefName": pr["base"]["ref"],
                "authorAssociation": "NONE",
                "author": {"__typename": pr["user"]["type"], "login": pr["user"]["login"].removesuffix("[bot]")},
                "headRepository": {"nameWithOwner": pr["head"]["repo"]["full_name"]},
                "files": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            }
            for (repository, _), pr in sorted(self.prs.items())
            if repository == nrepo and pr["state"] == "open"
        ]
        return {
            "defaultBranchRef": {"name": self.default_branch.get(nrepo, "main")},
            "pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes},
        }

    def _handle_git_data(self, method: str, nrepo: str, sub: str, json_body: dict[str, Any] | None) -> MagicMock | None:
        if method == "GET" and sub.startswith("git/commits/"):
            sha = sub.removeprefix("git/commits/")
            if (nrepo, sha) not in self.commit_tree:
                return _json_resp(404)
            return _json_resp(
                200,
                {
                    "sha": sha,
                    "tree": {"sha": self.commit_tree[(nrepo, sha)]},
                    "parents": [{"sha": p} for p in self.commit_parents.get((nrepo, sha), [])],
                },
            )
        if method == "POST" and sub == "git/blobs":
            raw = base64.b64decode(str((json_body or {}).get("content") or "")).decode("utf-8")
            bsha = self._new_sha("blob")
            self.blobs[(nrepo, bsha)] = raw
            return _json_resp(201, {"sha": bsha})
        if method == "POST" and sub == "git/trees":
            base_files = dict(self.trees.get((nrepo, str((json_body or {}).get("base_tree") or "")), {}))
            for entry in (json_body or {}).get("tree") or []:
                path = str(entry["path"])
                if entry.get("sha") is None and "content" not in entry:
                    base_files.pop(path, None)
                elif "content" in entry:
                    base_files[path] = str(entry["content"])
                elif isinstance(entry.get("sha"), str):
                    base_files[path] = self.blobs[(nrepo, str(entry["sha"]))]
            tsha = self._new_sha("tree")
            self.trees[(nrepo, tsha)] = base_files
            return _json_resp(201, {"sha": tsha})
        if method == "POST" and sub == "git/commits":
            tsha = str((json_body or {})["tree"])
            parents = [str(p) for p in (json_body or {}).get("parents") or []]
            csha = self._new_sha("commit")
            self.commits[(nrepo, csha)] = dict(self.trees.get((nrepo, tsha), {}))
            self.commit_tree[(nrepo, csha)] = tsha
            self.commit_parents[(nrepo, csha)] = parents
            return _json_resp(201, {"sha": csha})
        return None

    def _handle_refs(self, method: str, nrepo: str, sub: str, json_body: dict[str, Any] | None) -> MagicMock | None:
        if method == "POST" and sub == "git/refs":
            branch = str((json_body or {})["ref"]).removeprefix("refs/heads/")
            if (nrepo, branch) in self.branches:
                return _json_resp(422, {"message": "Reference already exists"})
            self.branches[(nrepo, branch)] = str((json_body or {})["sha"])
            return _json_resp(201, {"ref": f"refs/heads/{branch}"})
        if method == "GET" and sub.startswith("git/ref/heads/"):
            branch = unquote(sub.removeprefix("git/ref/heads/"))
            sha = self.branches.get((nrepo, branch))
            return _json_resp(200, {"object": {"sha": sha}}) if sha else _json_resp(404)
        if method == "DELETE" and sub.startswith("git/refs/heads/"):
            branch = unquote(sub.removeprefix("git/refs/heads/"))
            self.deleted_branches.append((nrepo, branch))
            self.branches.pop((nrepo, branch), None)
            return _json_resp(204)
        return None

    def _handle_pulls(self, method: str, nrepo: str, sub: str, json_body: dict[str, Any] | None) -> MagicMock | None:
        if method == "GET" and sub == "pulls":
            return _json_resp(200, [p for (r, _), p in sorted(self.prs.items()) if r == nrepo and p["state"] == "open"])
        if not sub.startswith("pulls/"):
            return None
        tail = sub.removeprefix("pulls/")
        if tail.endswith(("/reviews", "/commits")):
            return _json_resp(200, [])
        pr = self.prs.get((nrepo, int(tail)))
        if pr is None:
            return _json_resp(404)
        if method == "PATCH" and isinstance(json_body, dict):
            pr.update(json_body)
        return _json_resp(200, pr)

    def api_request(
        self,
        _gh: GitHubIntegration,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        **_kwargs: object,
    ) -> MagicMock:
        if method == "POST" and path == "/graphql":
            return _json_resp(200, self._handle_graphql_objects((json_body or {}).get("variables") or {}))
        parts = path.strip("/").split("/", 3)
        if len(parts) < 4 or parts[0] != "repos":
            raise AssertionError(f"Unexpected GitHub request: {method} {path}")
        nrepo, sub = self._norm(f"{parts[1]}/{parts[2]}"), parts[3]

        for handler in (self._handle_git_data, self._handle_refs, self._handle_pulls):
            if (res := handler(method, nrepo, sub, json_body)) is not None:
                return res
        if (
            method == "GET"
            and sub.startswith("commits/")
            and (headers or {}).get("Accept") == "application/vnd.github.diff"
        ):
            return _json_resp(200, text=self.diffs.get((nrepo, sub.removeprefix("commits/")), ""))
        if method == "GET" and sub.startswith("issues/"):
            return _json_resp(200, {"closed_by": {"login": "dev-reviewer"}})
        if method == "GET" and sub.startswith("contents/"):
            rel = unquote(sub.removeprefix("contents/"))
            ref = str((params or {}).get("ref") or self.default_branch.get(nrepo, "main"))
            text = self.commits.get((nrepo, self.branches.get((nrepo, ref), ref)), {}).get(rel)
            return _json_resp(200, text=text) if text is not None else _json_resp(404)
        raise AssertionError(f"Unhandled fake GitHub request: {method} {path}")

    def create_pull_request(
        self,
        gh: GitHubIntegration,
        repo_name: str,
        *,
        title: str,
        body: str,
        head_branch: str,
        base_branch: str | None = None,
        draft: bool = False,
    ) -> dict[str, Any]:
        owner = str(gh.integration.config.get("account", {}).get("name", "acme"))
        repo = f"{owner}/{repo_name}"
        nrepo = self._norm(repo)
        for (r, _), existing in self.prs.items():
            if r == nrepo and existing["state"] == "open" and existing["head"]["ref"] == head_branch:
                return {"success": False, "status_code": 422}
        num = self.next_pr.get(nrepo, 0) + 1
        self.next_pr[nrepo] = num
        url = f"https://github.com/{repo}/pull/{num}"
        self.prs[(nrepo, num)] = {
            "number": num,
            "html_url": url,
            "title": title,
            "body": body,
            "state": "open",
            "merged": False,
            "merged_at": None,
            "merge_commit_sha": None,
            "created_at": "2026-12-03T00:00:00Z",
            "closed_at": None,
            "draft": draft,
            "user": {"login": "posthog-app[bot]", "type": "Bot"},
            "head": {"ref": head_branch, "repo": {"full_name": repo}},
            "base": {"ref": base_branch or self.default_branch.get(nrepo, "main"), "repo": {"full_name": repo}},
        }
        return {"success": True, "pr_number": num, "pr_url": url}

    def get_open_pull_request_for_head(
        self, _gh: GitHubIntegration, repo: str, head_branch: str
    ) -> dict[str, Any] | None:
        nrepo = self._norm(repo)
        for (r, _), pr in self.prs.items():
            if r == nrepo and pr["state"] == "open" and pr["head"]["ref"] == head_branch:
                return {"number": pr["number"], "url": pr["html_url"]}
        return None

    def request_pull_request_reviews(
        self, _gh: GitHubIntegration, repo: str, pr_number: int, reviewers: list[str]
    ) -> dict[str, Any]:
        del repo, pr_number
        return {"success": True, "requested_reviewers": list(reviewers)}

    def get_pull_request(self, _gh: GitHubIntegration, repo: str, pr_number: int) -> dict[str, Any]:
        del repo, pr_number
        return {"success": True, "requested_reviewers": []}


def _dir_to_files(root: Path, *, skip_git: bool = True) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if skip_git and (rel.startswith(".git/") or "/.git/" in rel):
            continue
        out[rel] = path.read_text(encoding="utf-8")
    return out


def _git_commit_repo(repo_dir: Path, files: Mapping[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        dest = repo_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    for cmd in (
        ["git", "-C", str(repo_dir), "init", "-q"],
        ["git", "-C", str(repo_dir), "add", "-A"],
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@posthog.local",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "--no-gpg-sign",
            "--allow-empty",
            "-m",
            "base",
        ],
    ):
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=15)
    return subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, timeout=15
    ).stdout.strip()


def _seed_cross_product_workspace(ws: SampleWorkspace) -> None:
    api_path = ws.facts_dir / "facts/sample-product/api.jsonl"
    rows = [json.loads(line) for line in api_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        if row["fact_code"] == "PROD-API-F-0002":
            row["ports"] = [{"kind": "config", "direction": "emit", "key": "max_batch_bytes"}]
    api_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    (ws.facts_dir / "outline/billing").mkdir(parents=True, exist_ok=True)
    (ws.facts_dir / "outline/billing/tool.yml").write_text(
        yaml.safe_dump(
            {
                "tool": {"code": "BIL", "name": "Billing"},
                "docs_path": "/docs/billing",
                "docs_roots": ["contents/docs/billing"],
                "repo_prefixes": {"app": ["src/billing/"]},
                "chapters": [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    bil_path = ws.facts_dir / "facts/billing/api.jsonl"
    bil_rows = [json.loads(line) for line in bil_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    bil_rows[0]["ports"] = [{"kind": "config", "direction": "read", "key": "max_batch_bytes"}]
    bil_path.write_text("\n".join(json.dumps(r) for r in bil_rows) + "\n", encoding="utf-8")
    (ws.facts_dir / "data/billing.links.jsonl").write_text(
        json.dumps(
            {
                "kind": "ref",
                "dependent": "BIL-API-F-0001",
                "depends_on": "PROD-API-F-0002",
                "key": "MAX_BATCH_BYTES",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (ws.facts_dir / "data/billing.docsmap.json").write_text(
        json.dumps(
            {
                "tool": "billing",
                "pins": {"app": "base0001", "docs": "docs0001"},
                "totals": {"fresh": 1},
                "pages": [
                    {
                        "page": "/docs/billing/overview",
                        "source": "contents/docs/billing/overview.mdx",
                        "live": True,
                        "groups": [],
                        "pieces": [
                            make_piece(
                                piece_id="billing/overview#p1",
                                claim_codes=["BIL-ALL-C-000001"],
                                line=5,
                                end_line=5,
                                text="Billing meters batches up to the default batch size limit.",
                                facts=["BIL-API-F-0001"],
                            )
                        ],
                    }
                ],
                "findings": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (ws.docs_dir / "src/navs").mkdir(parents=True, exist_ok=True)
    (ws.docs_dir / "src/navs/index.js").write_text(DOCS_NAV_BASE, encoding="utf-8")


@asynccontextmanager
async def _e2e_temporal_stack(
    team: Any,
    user: Any,
    fake_gh: FakeThreeRepoGitHub,
    fake_s3: FakeSeaweedStorage,
    *,
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]],
) -> AsyncIterator[None]:
    await asyncio.to_thread(
        Integration.objects.create,
        team=team,
        kind="github",
        integration_id="9001",
        config={"account": {"name": "acme"}},
    )
    await asyncio.to_thread(
        Integration.objects.create,
        team=team,
        kind="github",
        integration_id="9002",
        config={"account": {"name": "PostHog"}},
    )

    def launch_without_queue(request: DocsRequest, *, team_id: int) -> None:
        writer = merge_workflow.writer_settings()
        assert writer is not None
        intake.launch_request(request, writer, team_id=team_id)

    @contextmanager
    def fake_evaluators(*_args: object, **_kwargs: object) -> Iterator[merge_workflow._DerivedEvaluators]:
        yield merge_workflow._DerivedEvaluators(
            claim=claim_evaluator, groom=lambda _cid, _text: (VerdictKind.CLEAR, "Groomed OK.")
        )

    def _unbound_gh_method(fn: Callable[..., Any]) -> Callable[..., Any]:
        def _call(gh_self: GitHubIntegration, *args: Any, **kwargs: Any) -> Any:
            return fn(gh_self, *args, **kwargs)

        return _call

    with (
        override_settings(GITHUB_APP_SLUG="posthog-app"),
        patch.dict(
            os.environ,
            {
                "KNOWLEDGE_WRITER_TEAM_ID": str(team.id),
                "KNOWLEDGE_WRITER_USER_ID": str(user.id),
                "KNOWLEDGE_WRITER_DOCS_REPOSITORY": "acme/docs",
                "KNOWLEDGE_WRITER_DOCS_PATHS": "contents/docs",
                "KNOWLEDGE_WRITER_SOURCE_REPOSITORIES": "acme/app",
                "KNOWLEDGE_WRITER_FACTS_REPOSITORY": "acme/register",
                "KNOWLEDGE_WRITER_FACTS_BRANCH": "feat/seed",
            },
        ),
        patch("products.knowledge_writer.backend.feature_flags.posthoganalytics.feature_enabled", return_value=True),
        patch.object(GitHubIntegration, "get_default_branch", return_value="main"),
        patch.object(GitHubIntegration, "api_request", _unbound_gh_method(fake_gh.api_request)),
        patch.object(GitHubIntegration, "_gh_graphql", _unbound_gh_method(fake_gh.gh_graphql)),
        patch.object(GitHubIntegration, "create_pull_request", _unbound_gh_method(fake_gh.create_pull_request)),
        patch.object(
            GitHubIntegration,
            "get_open_pull_request_for_head",
            _unbound_gh_method(fake_gh.get_open_pull_request_for_head),
        ),
        patch.object(
            GitHubIntegration,
            "request_pull_request_reviews",
            _unbound_gh_method(fake_gh.request_pull_request_reviews),
        ),
        patch.object(GitHubIntegration, "get_pull_request", _unbound_gh_method(fake_gh.get_pull_request)),
        patch.multiple(
            "posthog.storage.object_storage",
            write=MagicMock(side_effect=fake_s3.write),
            tag=MagicMock(side_effect=fake_s3.tag),
            head_object=MagicMock(side_effect=fake_s3.head_object),
            read_bytes=MagicMock(side_effect=fake_s3.read_bytes),
            read=MagicMock(side_effect=fake_s3.read),
        ),
        patch("products.knowledge_writer.backend.temporal.publish_workflow.signal_run_ended", new=AsyncMock()),
        patch("products.tasks.backend.logic.services.workflow_dispatch.enqueue_or_start_workflow"),
        patch("products.knowledge_writer.backend.logic.pull_requests.ph_scoped_capture"),
        patch.multiple(
            merge_workflow,
            is_within_check_budget=MagicMock(return_value=True),
            _derived_evaluators=MagicMock(side_effect=fake_evaluators),
            enqueue_docs_request=MagicMock(side_effect=launch_without_queue),
        ),
        patch.object(facts_publish, "ground_draft", return_value=GroundingResult(ran=True, unsupported_lines=())),
    ):
        yield


def _build_writer_change_bytes(
    base_files: Mapping[str, str],
    updated_files: Mapping[str, str],
) -> bytes:
    written: dict[str, str] = {}
    patches: dict[str, str] = {}
    for rel, head_text in updated_files.items():
        written[rel] = base64.b64encode(head_text.encode("utf-8")).decode("ascii")
        patches[rel] = git_unified_patch(base_files.get(rel, ""), head_text)
    return json.dumps({"written": written, "deleted": [], "patches": patches, "enforcers": []}).encode("utf-8")


def _run_writer_cli_json(argv: list[str], env: Mapping[str, str]) -> dict[str, Any]:
    res = run_cli(["--json", *argv], env=env)
    assert res.exit_code == 0, f"CLI failed for {argv}: {res.stderr}"
    return json.loads(res.stdout)


@pytest.mark.django_db(transaction=True)
async def test_e2e_temporal_happy_path_merge_to_verify_to_settle(team: Any, user: Any, tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "seed")
    _seed_cross_product_workspace(ws)
    facts_base_sha = "1" * 40
    docs_base_sha = "2" * 40
    sha_merge = "3" * 40
    merge_commit_sha = "4" * 40

    facts_files = _dir_to_files(ws.facts_dir.parent)
    docs_files = _dir_to_files(ws.docs_dir)
    app_base_files = _dir_to_files(ws.source_dir)
    # Exercise all 4 code-change buckets in one merged run:
    # 1. Untouched pinned code (validator.rs comment outside symbol -> tip-bumped FRESH, query.rs untouched FRESH)
    # 2. Changed existing code (limits.rs#MAX_BATCH_BYTES -> STALE -> edit + re-bind CLM-002 -> FRESH)
    # 3. Net-new code (limits.rs#max_batch_retries -> unmappedSymbols -> propose + new bound claim -> FRESH)
    # 4. Removed code (legacy_sync.py#list_legacy_syncs -> GONE -> retire + bind --removed -> tombstone & claim removed)
    bumped_validator_rs = app_base_files["src/ingest/validator.rs"] + "\n// trailing comment outside pinned symbol\n"
    new_limits_rs = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n\npub fn max_batch_retries() -> usize { 3 }\n"
    removed_legacy_py = "# legacy sync removed\n"
    app_head_files = {
        **app_base_files,
        "src/ingest/validator.rs": bumped_validator_rs,
        "src/ingest/limits.rs": new_limits_rs,
        "products/sample_product/backend/legacy_sync.py": removed_legacy_py,
    }
    source_patch = (
        "diff --git a/src/ingest/validator.rs b/src/ingest/validator.rs\n"
        "--- a/src/ingest/validator.rs\n"
        "+++ b/src/ingest/validator.rs\n"
        + git_unified_patch(app_base_files["src/ingest/validator.rs"], bumped_validator_rs)
        + "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "--- a/src/ingest/limits.rs\n"
        "+++ b/src/ingest/limits.rs\n"
        + git_unified_patch(app_base_files["src/ingest/limits.rs"], new_limits_rs)
        + "diff --git a/products/sample_product/backend/legacy_sync.py b/products/sample_product/backend/legacy_sync.py\n"
        "--- a/products/sample_product/backend/legacy_sync.py\n"
        "+++ b/products/sample_product/backend/legacy_sync.py\n"
        + git_unified_patch(app_base_files["products/sample_product/backend/legacy_sync.py"], removed_legacy_py)
    )

    fake_gh = FakeThreeRepoGitHub()
    fake_gh.seed_commit("acme/register", facts_base_sha, facts_files, branch="feat/seed")
    fake_gh.seed_commit("acme/docs", docs_base_sha, docs_files, branch="main")
    fake_gh.seed_commit("acme/app", sha_merge, app_head_files, branch="main", diff_text=source_patch)
    fake_gh.seed_pr(
        "acme/app",
        101,
        title="Raise batch cap, add retries, and remove legacy sync",
        head_branch="feat/batch",
        merge_commit_sha=sha_merge,
    )
    fake_s3 = FakeSeaweedStorage()

    def eval_claim(cid: str, _text: str) -> tuple[VerdictKind, str]:
        if cid in ("CLM-002", "CLM-003", "BIL-ALL-C-000001"):
            return VerdictKind.CONTRADICTED, "Batch cap increased to 12 MB and legacy sync removed."
        return VerdictKind.CLEAR, "Still accurate."

    async with _e2e_temporal_stack(team, user, fake_gh, fake_s3, claim_evaluator=eval_claim):
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with env.auto_time_skipping_disabled():
                async with Worker(
                    env.client,
                    task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                    workflows=[MergeCheckWorkflow, PublishWorkflow, WriterPullRequestWorkflow],
                    activities=[
                        run_merge_check_activity,
                        tell_docs_check_waiters_activity,
                        publish_docs_pull_request_activity,
                        settle_publication_activity,
                        settle_pull_request_activity,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    finished = await env.client.execute_workflow(
                        MergeCheckWorkflow.run,
                        MergeCheckInputs(
                            commit_sha=sha_merge, team_id=team.id, repository="acme/app", pull_request_number=101
                        ),
                        id=f"kw-e2e1-merge-{uuid4().hex}",
                        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                        execution_timeout=timedelta(minutes=5),
                    )
                    assert finished is not None and finished.status == "queued"

                    bubble_branch = f"knowledge-writer/facts-bubble-sample-product-{sha_merge[:12]}"
                    assert ("acme/register", bubble_branch) in fake_gh.branches
                    bubbled_billing = json.loads(
                        fake_gh.branch_files("acme/register", bubble_branch)["facts/data/billing.docsmap.json"]
                    )
                    assert bubbled_billing["pages"][0]["pieces"][0]["state"] == "contradicted"

                    task = await asyncio.to_thread(lambda: Task.objects.get(team_id=team.id))
                    run = await asyncio.to_thread(lambda: TaskRun.objects.get(task=task))
                    assert isinstance(task.state, dict)
                    stored_req = request_json.validate_python(task.state[REQUEST_STATE_KEY])
                    assert stored_req.triaged_facts is not None
                    assert "PROD-API-F-0001" not in stored_req.triaged_facts.stale_facts
                    assert "PROD-API-F-0001" not in stored_req.triaged_facts.gone_facts
                    assert "PROD-API-F-0002" in stored_req.triaged_facts.stale_facts
                    assert "PROD-PY-F-0001" in stored_req.triaged_facts.gone_facts
                    assert "src/ingest/limits.rs#max_batch_retries" in stored_req.triaged_facts.unmapped_symbols
                    assert {"CLM-002", "CLM-003"} <= set(stored_req.triaged_facts.contradicted_claims)

                    sandbox_env = run.state["internal_sandbox_env"]
                    assert sandbox_env[FACTS_DOCS_BASE_ENV] == docs_base_sha
                    assert sandbox_env[SOURCE_REPO_DIR_ENV] == "/tmp/workspace/repos/acme/app"
                    assert FACTS_DIFF_ENV in sandbox_env and sandbox_env[FACTS_DIFF_ENV].endswith("/facts-source.patch")
                    assert "SOURCE_REPO_DIR" in task.description and "final source of truth" in task.description

                    # Drive writer turn with real facts_cli
                    sb_root = tmp_path / "sandbox"
                    sb_facts = sb_root / "facts-repo"
                    sb_docs = sb_root / "docs-repo"
                    sb_src = sb_root / "app-repo"
                    _git_commit_repo(sb_facts, facts_files)
                    sb_docs_base = _git_commit_repo(sb_docs, docs_files)
                    for rel, content in app_head_files.items():
                        dst = sb_src / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_text(content, encoding="utf-8")
                    diff_blob_path = next(p for p in fake_s3.blobs if p.endswith("/facts-source.patch"))
                    sb_diff = sb_root / "facts-source.patch"
                    sb_diff.write_bytes(fake_s3.blobs[diff_blob_path])

                    cli_env = {
                        FACTS_STAGE_ENV: "writer",
                        FACTS_PRODUCT_ENV: "sample-product",
                        FACTS_RUN_ID_ENV: sandbox_env[FACTS_RUN_ID_ENV],
                        FACTS_REPO_DIR_ENV: str(sb_facts),
                        "DOCS_REPO_DIR": str(sb_docs),
                        SOURCE_REPO_DIR_ENV: str(sb_src),
                        FACTS_DOCS_BASE_ENV: sb_docs_base,
                        FACTS_DIFF_ENV: str(sb_diff),
                        FACTS_TRIAGED_STATE_ENV: sandbox_env[FACTS_TRIAGED_STATE_ENV],
                    }
                    _run_writer_cli_json(
                        [
                            "edit",
                            "PROD-API-F-0002",
                            "--summary",
                            "Caps default batch payload size at 12 MB.",
                            "--pin",
                            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
                            "--quote",
                            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
                            "--port",
                            "config:emit:max_batch_bytes",
                        ],
                        cli_env,
                    )
                    prop_out = _run_writer_cli_json(
                        [
                            "propose",
                            "--surface",
                            "api",
                            "--summary",
                            "Retries failed batch writes up to 3 times.",
                            "--pin",
                            "app:src/ingest/limits.rs#max_batch_retries",
                            "--quote",
                            "pub fn max_batch_retries() -> usize { 3 }",
                            "--port",
                            "config:emit:max_batch_retries",
                        ],
                        cli_env,
                    )
                    minted_code = prop_out["code"]
                    _run_writer_cli_json(
                        ["retire", "PROD-PY-F-0001", "--reason", "Legacy sync helper removed."],
                        cli_env,
                    )

                    updated_overview = (
                        docs_files["contents/docs/sample-product/overview.mdx"]
                        .replace("5 MB", "12 MB")
                        .replace("Configure legacy syncs from the Syncs endpoint.", "")
                        + "\nBatch ingestion retries failed writes up to 3 times.\n\n"
                        "Plan batch sizes to fit your workspace ingestion budget.\n"
                    )
                    (sb_docs / "contents/docs/sample-product/overview.mdx").write_text(
                        updated_overview, encoding="utf-8"
                    )
                    _run_writer_cli_json(
                        [
                            "bind",
                            "contents/docs/sample-product/overview.mdx",
                            "--line",
                            "9",
                            "--claim",
                            "CLM-002",
                            "--codes",
                            "PROD-API-F-0002",
                            "--why",
                            "Updated batch limit to 12 MB.",
                        ],
                        cli_env,
                    )
                    _run_writer_cli_json(
                        [
                            "bind",
                            "contents/docs/sample-product/overview.mdx",
                            "--claim",
                            "CLM-003",
                            "--removed",
                            "--why",
                            "Legacy sync removed.",
                        ],
                        cli_env,
                    )
                    new_claim_bind = _run_writer_cli_json(
                        [
                            "bind",
                            "contents/docs/sample-product/overview.mdx",
                            "--line",
                            "15",
                            "--codes",
                            minted_code,
                            "--why",
                            "Documented retry count.",
                        ],
                        cli_env,
                    )
                    new_claim_id = new_claim_bind["claimId"]
                    no_fact_bind = _run_writer_cli_json(
                        [
                            "bind",
                            "contents/docs/sample-product/overview.mdx",
                            "--line",
                            "17",
                            "--prose",
                            "docs#capacity-guidance",
                            "--why",
                            "Conceptual capacity guidance.",
                        ],
                        cli_env,
                    )
                    _run_writer_cli_json(
                        [
                            "contest",
                            "no-fact",
                            "--target",
                            no_fact_bind["claimId"],
                            "--why",
                            "Conceptual capacity guidance has no single code pin.",
                        ],
                        cli_env,
                    )
                    _run_writer_cli_json(["export", "--out", str(sb_facts / ".git/facts-change.json")], cli_env)
                    raw_facts = (sb_facts / ".git/facts-change.json").read_bytes()

                    updated_nav = DOCS_NAV_BASE.replace(
                        "  { name: 'Changelog', url: '/changelog' },\n",
                        "  { name: 'Batch retries', url: '/docs/sample-product/overview' },\n"
                        "  { name: 'Changelog', url: '/changelog' },\n",
                    )
                    raw_writer = _build_writer_change_bytes(
                        docs_files,
                        {
                            "contents/docs/sample-product/overview.mdx": updated_overview,
                            "src/navs/index.js": updated_nav,
                        },
                    )
                    await asyncio.to_thread(fake_s3.attach_output_artifact, run, FACTS_CHANGE_ARTIFACT_NAME, raw_facts)
                    await asyncio.to_thread(
                        fake_s3.attach_output_artifact, run, WRITER_CHANGE_ARTIFACT_NAME, raw_writer
                    )

                    # Publish via real Temporal PublishWorkflow
                    await env.client.execute_workflow(
                        PublishWorkflow.run,
                        PublishInputs(task_run_id=str(run.id), team_id=team.id),
                        id=f"kw-e2e1-publish-{uuid4().hex}",
                        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                        execution_timeout=timedelta(minutes=5),
                    )

                    docs_prs = [pr for (r, _), pr in fake_gh.prs.items() if r == "acme/docs"]
                    assert len(docs_prs) == 1
                    docs_pr = docs_prs[0]
                    assert docs_pr["draft"] is True
                    assert "should:no-fact" in docs_pr["body"]

                    await asyncio.to_thread(task.refresh_from_db)
                    assert isinstance(task.state, dict)
                    ptr = staged_facts_pointer_json.validate_python(task.state[STAGED_FACTS_CHANGE_STATE_KEY])
                    assert ptr.verified_sha256 == hashlib.sha256(raw_facts).hexdigest()
                    assert ptr.settled is False and ptr.settlement_status == "pending"

                    # Reviewer adds a note above CLM-002 before merging (tests D16 line re-anchoring)
                    merged_overview = updated_overview.replace(
                        "## Events and limits\n\n",
                        "## Events and limits\n\nReviewer note: limits apply per project.\n\n",
                    )
                    fake_gh.mark_pr_merged(
                        "acme/docs",
                        docs_pr["number"],
                        merge_commit_sha=merge_commit_sha,
                        merged_files={
                            **docs_files,
                            "contents/docs/sample-product/overview.mdx": merged_overview,
                            "src/navs/index.js": updated_nav,
                        },
                    )
                    await signal_pull_request_closed_workflow("acme/docs", docs_pr["number"], client=env.client)
                    pr_handle = env.client.get_workflow_handle(pull_request_workflow_id("acme/docs", docs_pr["number"]))
                    await asyncio.wait_for(pr_handle.result(), timeout=60)

    settle_branch = f"knowledge-writer/facts-settle-sample-product-pr{docs_pr['number']}"
    assert ("acme/register", settle_branch) in fake_gh.branches
    settled_files = fake_gh.branch_files("acme/register", settle_branch)
    verify_dir = tmp_path / "settled-verify"
    for rel, content in settled_files.items():
        dst = verify_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")

    settled_reg = load_register(verify_dir / "facts", "sample-product")
    # Bucket 1: untouched pinned code stays FRESH without docs edits
    assert settled_reg.facts["PROD-API-F-0001"].state == FactState.FRESH
    assert settled_reg.facts["PROD-API-F-0003"].state == FactState.FRESH
    assert settled_reg.claims["CLM-001"].state == ClaimState.FRESH
    assert settled_reg.claims["CLM-004"].state == ClaimState.FRESH
    # Bucket 2: changed existing code edited & re-bound, re-anchored after reviewer note
    assert settled_reg.facts["PROD-API-F-0002"].state == FactState.FRESH
    assert settled_reg.claims["CLM-002"].state == ClaimState.FRESH
    assert settled_reg.claims["CLM-002"].line == 11
    # Bucket 3: net-new code proposed & bound
    assert settled_reg.facts[minted_code].state == FactState.FRESH
    assert settled_reg.claims[new_claim_id].state == ClaimState.FRESH
    assert settled_reg.claims[new_claim_id].codes == (minted_code,)
    # Bucket 4: removed code retired with tombstone and claim removed from docsmap.json
    assert "PROD-PY-F-0001" not in settled_reg.facts
    assert "PROD-PY-F-0001" in settled_reg.retired
    assert settled_reg.retired["PROD-PY-F-0001"].reason == "Legacy sync helper removed."
    assert "CLM-003" not in settled_reg.claims
    settled_docsmap_raw = json.loads(settled_files["facts/data/sample-product.docsmap.json"])
    settled_claim_ids = {
        cid
        for page in settled_docsmap_raw["pages"]
        for piece in page["pieces"]
        for cid in (piece.get("claimCodes") or ())
    }
    assert "CLM-003" not in settled_claim_ids

    recorded_exc = load_recorded_exceptions(settled_reg.codes_meta)
    assert any(exc.rule == "no-fact" for exc in recorded_exc)
    assert settled_reg.settled_runs[ptr.run_id].outcome == SettleOutcome.MERGED
    assert settled_reg.code_referenced_hash == sha_merge
    assert ptr.facts_head_branch is not None
    assert ("acme/register", ptr.facts_head_branch) in fake_gh.deleted_branches

    await asyncio.to_thread(task.refresh_from_db)
    assert isinstance(task.state, dict)
    final_ptr = staged_facts_pointer_json.validate_python(task.state[STAGED_FACTS_CHANGE_STATE_KEY])
    assert final_ptr.settled is True and final_ptr.settlement_status == "merged"


def _create_direct_writer_task(
    team: Any,
    user: Any,
    *,
    dedupe_suffix: str,
    facts_base_sha: str,
    docs_base_sha: str,
    source_sha: str,
    triaged: TriagedFactsState,
    facts_run_id: str | None = None,
) -> tuple[Task, TaskRun]:
    req = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        source_url=f"https://github.com/acme/app/pull/{dedupe_suffix}",
        evidence="Derived update.",
        change_kind=DocsChangeKind.UPDATE,
        suggested_page_urls=("https://posthog.com/docs/sample-product/overview",),
        trigger_instructions="",
        dedupe_id=f"knowledge_writer:pull_request:{dedupe_suffix}",
        source_repository="acme/app",
        source_commit_sha=source_sha,
        source_author_login="dev-author",
        product_slug="sample-product",
        facts_base_sha=facts_base_sha,
        facts_branch="feat/seed",
        triaged_facts=triaged,
    )
    task_state: dict[str, object] = {
        REQUEST_STATE_KEY: request_json.dump_python(req, mode="json"),
        SOURCE_CHANGE_STATE_KEY: {"repository": "acme/app", "commit_sha": source_sha, "author_login": "dev-author"},
        PRODUCT_SLUG_STATE_KEY: "sample-product",
        FACTS_BASE_SHA_STATE_KEY: facts_base_sha,
        FACTS_BASE_BRANCH_STATE_KEY: "feat/seed",
        FACTS_HEAD_BRANCH_STATE_KEY: f"knowledge-writer/facts-sample-product-{dedupe_suffix}",
        BASE_SHA_STATE_KEY: docs_base_sha,
        HEAD_BRANCH_STATE_KEY: f"knowledge-writer/docs-{dedupe_suffix}",
        PUBLISH_STAGE_STATE_KEY: "queued",
    }
    if facts_run_id is not None:
        task_state[FACTS_RUN_ID_STATE_KEY] = facts_run_id
    task = Task.objects.create(
        team=team,
        title=f"Docs {dedupe_suffix}",
        description="Derived docs update",
        origin_product=tasks_facade.TaskOriginProduct.KNOWLEDGE_WRITER,
        created_by=user,
        repository="acme/docs",
        state=task_state,
    )
    run = task.create_run()
    return task, run


@pytest.mark.django_db(transaction=True)
async def test_e2e_temporal_forged_form_refused_at_publish_and_sha_mismatch_refused_at_settle(
    team: Any, user: Any, tmp_path: Path
) -> None:
    ws = given_workspace(tmp_path / "seed")
    facts_base_sha, docs_base_sha, sha_merge = "1" * 40, "2" * 40, "3" * 40
    facts_files = _dir_to_files(ws.facts_dir.parent)
    docs_files = _dir_to_files(ws.docs_dir)
    app_base_files = _dir_to_files(ws.source_dir)
    new_limits_rs = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
    app_head_files = {**app_base_files, "src/ingest/limits.rs": new_limits_rs}
    source_patch = (
        "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "--- a/src/ingest/limits.rs\n"
        "+++ b/src/ingest/limits.rs\n" + git_unified_patch(app_base_files["src/ingest/limits.rs"], new_limits_rs)
    )
    fake_gh = FakeThreeRepoGitHub()
    fake_gh.seed_commit("acme/register", facts_base_sha, facts_files, branch="feat/seed")
    fake_gh.seed_commit("acme/docs", docs_base_sha, docs_files, branch="main")
    fake_gh.seed_commit("acme/app", sha_merge, app_head_files, branch="main", diff_text=source_patch)
    fake_s3 = FakeSeaweedStorage()
    triaged = TriagedFactsState(stale_facts=("PROD-API-F-0002",), contradicted_claims=("CLM-002",))

    # Build a valid staged change for Part B and forged variants for Part A
    sb_facts = tmp_path / "sb-facts"
    sb_docs = tmp_path / "sb-docs"
    sb_src = tmp_path / "sb-src"
    _git_commit_repo(sb_facts, facts_files)
    sb_docs_base = _git_commit_repo(sb_docs, docs_files)
    for rel, content in app_head_files.items():
        dst = sb_src / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    sb_diff = tmp_path / "sb.patch"
    sb_diff.write_text(source_patch, encoding="utf-8")
    triaged_json = json.dumps({"stale_facts": ["PROD-API-F-0002"], "contradicted_claims": ["CLM-002"]})
    cli_env = {
        FACTS_STAGE_ENV: "writer",
        FACTS_PRODUCT_ENV: "sample-product",
        FACTS_RUN_ID_ENV: "run-valid-b",
        FACTS_REPO_DIR_ENV: str(sb_facts),
        "DOCS_REPO_DIR": str(sb_docs),
        SOURCE_REPO_DIR_ENV: str(sb_src),
        FACTS_DOCS_BASE_ENV: sb_docs_base,
        FACTS_DIFF_ENV: str(sb_diff),
        FACTS_TRIAGED_STATE_ENV: triaged_json,
    }
    _run_writer_cli_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        cli_env,
    )
    updated_overview = docs_files["contents/docs/sample-product/overview.mdx"].replace("5 MB", "12 MB")
    (sb_docs / "contents/docs/sample-product/overview.mdx").write_text(updated_overview, encoding="utf-8")
    _run_writer_cli_json(
        [
            "bind",
            "contents/docs/sample-product/overview.mdx",
            "--line",
            "9",
            "--claim",
            "CLM-002",
            "--codes",
            "PROD-API-F-0002",
            "--why",
            "Updated batch limit to 12 MB.",
        ],
        cli_env,
    )
    _run_writer_cli_json(["export", "--out", str(sb_facts / ".git/facts-change.json")], cli_env)
    valid_facts_bytes = (sb_facts / ".git/facts-change.json").read_bytes()
    valid_writer_bytes = _build_writer_change_bytes(
        docs_files, {"contents/docs/sample-product/overview.mdx": updated_overview}
    )

    # Part A(a): forged facts-change proposing an unchanged line not added in diff
    forged_not_new = json.loads(valid_facts_bytes)
    forged_not_new["run_id"] = "run-forged-a"
    forged_not_new["staged"]["proposed"].append(
        {
            "code": "PROD-API-F-0011",
            "surface": "api",
            "summary": "Forged unchanged line.",
            "flag": None,
            "ports": [],
            "pins": [
                {
                    "repo": "app",
                    "path": "src/ingest/validator.rs",
                    "symbol": "validate_batch",
                    "commit": sha_merge,
                    "md5": "0" * 32,
                    "quote": 'let event_tag = "$batch_item";',
                }
            ],
        }
    )
    forged_a_bytes = json.dumps(forged_not_new).encode("utf-8")

    # Part A(b): unattributed sentence added on overview.mdx omitted from staged.bindings
    forged_b_overview = updated_overview + "\nUnattributed sentence without any binding.\n"
    forged_b_writer = _build_writer_change_bytes(
        docs_files, {"contents/docs/sample-product/overview.mdx": forged_b_overview}
    )
    forged_b_facts_obj = json.loads(valid_facts_bytes)
    forged_b_facts_obj["run_id"] = "run-forged-b"
    forged_b_facts = json.dumps(forged_b_facts_obj).encode("utf-8")

    settle_attempts = 0
    real_settle = facts_settle.settle_derived_register_if_staged

    def counting_settle(*args: Any, **kwargs: Any) -> Any:
        nonlocal settle_attempts
        settle_attempts += 1
        return real_settle(*args, **kwargs)

    async with _e2e_temporal_stack(
        team, user, fake_gh, fake_s3, claim_evaluator=lambda _c, _t: (VerdictKind.CLEAR, "ok")
    ):
        with patch(
            "products.knowledge_writer.backend.logic.pull_requests.settle_derived_register_if_staged",
            side_effect=counting_settle,
        ):
            task_a, run_a = await asyncio.to_thread(
                _create_direct_writer_task,
                team,
                user,
                dedupe_suffix="forged-a",
                facts_base_sha=facts_base_sha,
                docs_base_sha=docs_base_sha,
                source_sha=sha_merge,
                triaged=triaged,
                facts_run_id="run-forged-a",
            )
            await asyncio.to_thread(fake_s3.attach_output_artifact, run_a, FACTS_CHANGE_ARTIFACT_NAME, forged_a_bytes)
            await asyncio.to_thread(
                fake_s3.attach_output_artifact, run_a, WRITER_CHANGE_ARTIFACT_NAME, valid_writer_bytes
            )

            task_b, run_b = await asyncio.to_thread(
                _create_direct_writer_task,
                team,
                user,
                dedupe_suffix="forged-b",
                facts_base_sha=facts_base_sha,
                docs_base_sha=docs_base_sha,
                source_sha=sha_merge,
                triaged=triaged,
                facts_run_id="run-forged-b",
            )
            await asyncio.to_thread(fake_s3.attach_output_artifact, run_b, FACTS_CHANGE_ARTIFACT_NAME, forged_b_facts)
            await asyncio.to_thread(fake_s3.attach_output_artifact, run_b, WRITER_CHANGE_ARTIFACT_NAME, forged_b_writer)

            task_c, run_c = await asyncio.to_thread(
                _create_direct_writer_task,
                team,
                user,
                dedupe_suffix="tamper-c",
                facts_base_sha=facts_base_sha,
                docs_base_sha=docs_base_sha,
                source_sha=sha_merge,
                triaged=triaged,
                facts_run_id="run-valid-b",
            )
            facts_c_path = await asyncio.to_thread(
                fake_s3.attach_output_artifact, run_c, FACTS_CHANGE_ARTIFACT_NAME, valid_facts_bytes
            )
            await asyncio.to_thread(
                fake_s3.attach_output_artifact, run_c, WRITER_CHANGE_ARTIFACT_NAME, valid_writer_bytes
            )

            async with await WorkflowEnvironment.start_time_skipping() as env:
                with env.auto_time_skipping_disabled():
                    async with Worker(
                        env.client,
                        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                        workflows=[PublishWorkflow, WriterPullRequestWorkflow],
                        activities=[
                            publish_docs_pull_request_activity,
                            settle_publication_activity,
                            settle_pull_request_activity,
                        ],
                        workflow_runner=UnsandboxedWorkflowRunner(),
                    ):
                        # Part A(a)
                        await env.client.execute_workflow(
                            PublishWorkflow.run,
                            PublishInputs(task_run_id=str(run_a.id), team_id=team.id),
                            id=f"kw-e2e2-a-{uuid4().hex}",
                            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                            execution_timeout=timedelta(minutes=5),
                        )
                        await asyncio.to_thread(task_a.refresh_from_db)
                        assert isinstance(task_a.state, dict)
                        assert task_a.state[PUBLISH_STAGE_STATE_KEY] == "refused"
                        assert "verify_refused:" in str(task_a.state[PULL_REQUEST_FAILURE_STATE_KEY])
                        assert "must:not-new" in str(task_a.state[PULL_REQUEST_FAILURE_STATE_KEY])
                        assert STAGED_FACTS_CHANGE_STATE_KEY not in task_a.state

                        # Part A(b)
                        await env.client.execute_workflow(
                            PublishWorkflow.run,
                            PublishInputs(task_run_id=str(run_b.id), team_id=team.id),
                            id=f"kw-e2e2-b-{uuid4().hex}",
                            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                            execution_timeout=timedelta(minutes=5),
                        )
                        await asyncio.to_thread(task_b.refresh_from_db)
                        assert isinstance(task_b.state, dict)
                        assert task_b.state[PUBLISH_STAGE_STATE_KEY] == "refused"
                        assert "verify_refused:" in str(task_b.state[PULL_REQUEST_FAILURE_STATE_KEY])
                        assert "must:unattributed-text" in str(task_b.state[PULL_REQUEST_FAILURE_STATE_KEY])
                        assert STAGED_FACTS_CHANGE_STATE_KEY not in task_b.state
                        assert fake_gh.prs == {}

                        # Part B: publish valid run, then tamper SeaweedFS blob before merge
                        await env.client.execute_workflow(
                            PublishWorkflow.run,
                            PublishInputs(task_run_id=str(run_c.id), team_id=team.id),
                            id=f"kw-e2e2-c-{uuid4().hex}",
                            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                            execution_timeout=timedelta(minutes=5),
                        )
                        docs_pr = next(pr for (r, _), pr in fake_gh.prs.items() if r == "acme/docs")
                        fake_s3.blobs[facts_c_path] = valid_facts_bytes.replace(b"12 MB", b"99 MB")
                        fake_gh.mark_pr_merged(
                            "acme/docs",
                            docs_pr["number"],
                            merge_commit_sha="9" * 40,
                            merged_files={**docs_files, "contents/docs/sample-product/overview.mdx": updated_overview},
                        )
                        await signal_pull_request_closed_workflow("acme/docs", docs_pr["number"], client=env.client)
                        pr_handle = env.client.get_workflow_handle(
                            pull_request_workflow_id("acme/docs", docs_pr["number"])
                        )
                        await asyncio.wait_for(pr_handle.result(), timeout=60)

            assert settle_attempts == 1
            await asyncio.to_thread(task_c.refresh_from_db)
            assert isinstance(task_c.state, dict)
            aborted_ptr = staged_facts_pointer_json.validate_python(task_c.state[STAGED_FACTS_CHANGE_STATE_KEY])
            assert aborted_ptr.settled is True
            assert aborted_ptr.settlement_status == "aborted"
            assert aborted_ptr.settle_error == "staged_sha256_mismatch"
            assert not any("facts-settle-" in b for _, b in fake_gh.branches)

            # Calling settle_derived_register_if_staged directly raises FactsChangeRefused("staged_sha256_mismatch")
            def _reset_pending() -> None:
                assert isinstance(task_c.state, dict)
                task_c.state[STAGED_FACTS_CHANGE_STATE_KEY]["settled"] = False
                task_c.state[STAGED_FACTS_CHANGE_STATE_KEY]["settlement_status"] = "pending"
                task_c.save(update_fields=["state"])

            await asyncio.to_thread(_reset_pending)
            with pytest.raises(FactsChangeRefused, match="staged_sha256_mismatch"):
                await asyncio.to_thread(
                    settle_derived_register_if_staged, team.id, "acme/docs", docs_pr["number"], merged=True
                )


@pytest.mark.django_db(transaction=True)
async def test_e2e_temporal_closed_docs_pr_records_settled_run_with_zero_mutations(
    team: Any, user: Any, tmp_path: Path
) -> None:
    ws = given_workspace(tmp_path / "seed")
    facts_base_sha, docs_base_sha, sha_merge = "1" * 40, "2" * 40, "3" * 40
    facts_files = _dir_to_files(ws.facts_dir.parent)
    docs_files = _dir_to_files(ws.docs_dir)
    app_base_files = _dir_to_files(ws.source_dir)
    new_limits_rs = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n\npub fn max_batch_retries() -> usize { 3 }\n"
    app_head_files = {
        **app_base_files,
        "src/ingest/limits.rs": new_limits_rs,
        "products/sample_product/backend/legacy_sync.py": "# removed\n",
    }
    source_patch = (
        "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "--- a/src/ingest/limits.rs\n"
        "+++ b/src/ingest/limits.rs\n"
        + git_unified_patch(app_base_files["src/ingest/limits.rs"], new_limits_rs)
        + "diff --git a/products/sample_product/backend/legacy_sync.py b/products/sample_product/backend/legacy_sync.py\n"
        "--- a/products/sample_product/backend/legacy_sync.py\n"
        "+++ b/products/sample_product/backend/legacy_sync.py\n"
        + git_unified_patch(app_base_files["products/sample_product/backend/legacy_sync.py"], "# removed\n")
    )
    fake_gh = FakeThreeRepoGitHub()
    fake_gh.seed_commit("acme/register", facts_base_sha, facts_files, branch="feat/seed")
    fake_gh.seed_commit("acme/docs", docs_base_sha, docs_files, branch="main")
    fake_gh.seed_commit("acme/app", sha_merge, app_head_files, branch="main", diff_text=source_patch)
    fake_s3 = FakeSeaweedStorage()

    sb_facts = tmp_path / "sb-facts"
    sb_docs = tmp_path / "sb-docs"
    sb_src = tmp_path / "sb-src"
    _git_commit_repo(sb_facts, facts_files)
    sb_docs_base = _git_commit_repo(sb_docs, docs_files)
    for rel, content in app_head_files.items():
        dst = sb_src / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    sb_diff = tmp_path / "sb.patch"
    sb_diff.write_text(source_patch, encoding="utf-8")
    triaged = TriagedFactsState(
        stale_facts=("PROD-API-F-0002",),
        gone_facts=("PROD-PY-F-0001",),
        contradicted_claims=("CLM-002", "CLM-003"),
    )
    cli_env = {
        FACTS_STAGE_ENV: "writer",
        FACTS_PRODUCT_ENV: "sample-product",
        FACTS_RUN_ID_ENV: "run-closed-noop",
        FACTS_REPO_DIR_ENV: str(sb_facts),
        "DOCS_REPO_DIR": str(sb_docs),
        SOURCE_REPO_DIR_ENV: str(sb_src),
        FACTS_DOCS_BASE_ENV: sb_docs_base,
        FACTS_DIFF_ENV: str(sb_diff),
        FACTS_TRIAGED_STATE_ENV: json.dumps(
            {
                "stale_facts": ["PROD-API-F-0002"],
                "gone_facts": ["PROD-PY-F-0001"],
                "contradicted_claims": ["CLM-002", "CLM-003"],
            }
        ),
    }
    _run_writer_cli_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        cli_env,
    )
    first_prop = _run_writer_cli_json(
        [
            "propose",
            "--surface",
            "api",
            "--summary",
            "Retries failed batch writes up to 3 times.",
            "--pin",
            "app:src/ingest/limits.rs#max_batch_retries",
            "--quote",
            "pub fn max_batch_retries() -> usize { 3 }",
        ],
        cli_env,
    )
    _run_writer_cli_json(["retire", "PROD-PY-F-0001", "--reason", "Legacy sync helper removed."], cli_env)
    updated_overview = (
        docs_files["contents/docs/sample-product/overview.mdx"]
        .replace("5 MB", "12 MB")
        .replace("Configure legacy syncs from the Syncs endpoint.", "")
        + "\nBatch ingestion retries failed writes up to 3 times.\n"
    )
    (sb_docs / "contents/docs/sample-product/overview.mdx").write_text(updated_overview, encoding="utf-8")
    _run_writer_cli_json(
        [
            "bind",
            "contents/docs/sample-product/overview.mdx",
            "--line",
            "9",
            "--claim",
            "CLM-002",
            "--codes",
            "PROD-API-F-0002",
            "--why",
            "Updated limit to 12 MB.",
        ],
        cli_env,
    )
    _run_writer_cli_json(
        [
            "bind",
            "contents/docs/sample-product/overview.mdx",
            "--claim",
            "CLM-003",
            "--removed",
            "--why",
            "Legacy sync removed.",
        ],
        cli_env,
    )
    _run_writer_cli_json(
        [
            "bind",
            "contents/docs/sample-product/overview.mdx",
            "--line",
            "15",
            "--codes",
            first_prop["code"],
            "--why",
            "Documented retry count.",
        ],
        cli_env,
    )
    _run_writer_cli_json(["export", "--out", str(sb_facts / ".git/facts-change.json")], cli_env)
    raw_facts = (sb_facts / ".git/facts-change.json").read_bytes()
    raw_writer = _build_writer_change_bytes(docs_files, {"contents/docs/sample-product/overview.mdx": updated_overview})

    async with _e2e_temporal_stack(
        team, user, fake_gh, fake_s3, claim_evaluator=lambda _c, _t: (VerdictKind.CLEAR, "ok")
    ):
        task, run = await asyncio.to_thread(
            _create_direct_writer_task,
            team,
            user,
            dedupe_suffix="closed-noop",
            facts_base_sha=facts_base_sha,
            docs_base_sha=docs_base_sha,
            source_sha=sha_merge,
            triaged=triaged,
        )
        await asyncio.to_thread(fake_s3.attach_output_artifact, run, FACTS_CHANGE_ARTIFACT_NAME, raw_facts)
        await asyncio.to_thread(fake_s3.attach_output_artifact, run, WRITER_CHANGE_ARTIFACT_NAME, raw_writer)

        async with await WorkflowEnvironment.start_time_skipping() as env:
            with env.auto_time_skipping_disabled():
                async with Worker(
                    env.client,
                    task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                    workflows=[PublishWorkflow, WriterPullRequestWorkflow],
                    activities=[
                        publish_docs_pull_request_activity,
                        settle_publication_activity,
                        settle_pull_request_activity,
                    ],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    await env.client.execute_workflow(
                        PublishWorkflow.run,
                        PublishInputs(task_run_id=str(run.id), team_id=team.id),
                        id=f"kw-e2e3-pub-{uuid4().hex}",
                        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                        execution_timeout=timedelta(minutes=5),
                    )
                    docs_pr = next(pr for (r, _), pr in fake_gh.prs.items() if r == "acme/docs")
                    facts_preview_pr = next(pr for (r, _), pr in fake_gh.prs.items() if r == "acme/register")
                    assert docs_pr["draft"] is False
                    assert facts_preview_pr["draft"] is True
                    fake_gh.mark_pr_closed("acme/docs", docs_pr["number"])
                    await signal_pull_request_closed_workflow("acme/docs", docs_pr["number"], client=env.client)
                    pr_handle = env.client.get_workflow_handle(pull_request_workflow_id("acme/docs", docs_pr["number"]))
                    await asyncio.wait_for(pr_handle.result(), timeout=60)

        settle_branch = f"knowledge-writer/facts-settle-sample-product-pr{docs_pr['number']}"
        settled_files = fake_gh.branch_files("acme/register", settle_branch)
        for untouched in (
            "facts/facts/sample-product/api.jsonl",
            "facts/facts/sample-product/py.jsonl",
            "facts/data/sample-product.docsmap.json",
            "facts/repos.yml",
        ):
            assert settled_files[untouched] == facts_files[untouched]

        base_codes = yaml.safe_load(facts_files["facts/data/sample-product.codes.yml"])
        settled_codes = yaml.safe_load(settled_files["facts/data/sample-product.codes.yml"])
        assert settled_codes["leaves"] == base_codes["leaves"]
        assert settled_codes["retiredLeaves"] == base_codes["retiredLeaves"]
        assert settled_codes["settledRuns"]["run-closed-noop"]["outcome"] == "closed"
        assert settled_codes["settledRuns"]["run-closed-noop"]["pr"] == docs_pr["number"]

        # Verify placeholder was not burned on a second run proposing from the settled branch
        second_facts = tmp_path / "second-facts"
        _git_commit_repo(second_facts, settled_files)
        second_prop = _run_writer_cli_json(
            [
                "propose",
                "--surface",
                "api",
                "--summary",
                "Retries failed batch writes up to 3 times.",
                "--pin",
                "app:src/ingest/limits.rs#max_batch_retries",
                "--quote",
                "pub fn max_batch_retries() -> usize { 3 }",
            ],
            {**cli_env, FACTS_REPO_DIR_ENV: str(second_facts), FACTS_RUN_ID_ENV: "run-second-propose"},
        )
        assert second_prop["code"] == first_prop["code"]

        # Re-running settle_derived_register_if_staged against the already-settled branch is idempotent
        fake_gh.branches[("acme/register", "feat/seed")] = fake_gh.branches[("acme/register", settle_branch)]

        def _reopen_pointer() -> None:
            task.refresh_from_db()
            assert isinstance(task.state, dict)
            task.state[STAGED_FACTS_CHANGE_STATE_KEY]["settled"] = False
            task.state[STAGED_FACTS_CHANGE_STATE_KEY]["settlement_status"] = "pending"
            task.save(update_fields=["state"])

        await asyncio.to_thread(_reopen_pointer)
        replay_out = await asyncio.to_thread(
            settle_derived_register_if_staged, team.id, "acme/docs", docs_pr["number"], merged=False
        )
        assert replay_out is not None and replay_out.outcome == SettleOutcome.CLOSED


@pytest.mark.django_db(transaction=True)
async def test_e2e_temporal_triaged_state_seaweed_spillover_and_judge_cap_overflow(
    team: Any, user: Any, tmp_path: Path
) -> None:
    ws = given_workspace(tmp_path / "seed")
    long_prefix = "PROD-" + "-".join(["SEG"] * 38)
    facts_base_sha, docs_base_sha, sha_merge = "1" * 40, "2" * 40, "3" * 40
    limits_base = "pub const MAX_BATCH_BYTES: usize = 5_000_000;\n"
    limits_head = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"

    # Seed 450 invalidated facts (long valid CODE_RE codes so serialized TriagedFactsState is ~85 KiB > 64 KiB)
    # and 35 claims bound to the first fact so all 35 claims become STALE on merge check.
    many_rows = [
        make_fact_row(
            product="sample-product",
            fact_idx=i,
            fact_code=f"{long_prefix}-API-F-{i + 1:04d}",
            path="src/ingest/limits.rs",
            symbol="MAX_BATCH_BYTES",
            claim=f"Batch limit invariant #{i + 1} caps payload size at 5 MB.",
            quote="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            slice_text=limits_base,
            fact_type="limit",
        )
        for i in range(450)
    ]
    (ws.facts_dir / "facts/sample-product/api.jsonl").write_text(
        "\n".join(json.dumps(r) for r in many_rows) + "\n", encoding="utf-8"
    )
    first_code = str(many_rows[0]["fact_code"])
    pieces = [
        make_piece(
            piece_id=f"sample-product/overview#p{i + 1}",
            claim_codes=[f"CLM-{i + 1:03d}"],
            line=i + 5,
            end_line=i + 5,
            text=f"Claim {i + 1}: batch payloads support up to 5 MB by default.",
            facts=[first_code],
        )
        for i in range(35)
    ]
    (ws.facts_dir / "data/sample-product.docsmap.json").write_text(
        json.dumps(
            {
                "tool": "sample-product",
                "pins": {"app": "base0001", "docs": "docs0001"},
                "totals": {"fresh": 35},
                "pages": [
                    {
                        "page": "/docs/sample-product/overview",
                        "source": "contents/docs/sample-product/overview.mdx",
                        "live": True,
                        "groups": [],
                        "pieces": pieces,
                    }
                ],
                "findings": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    facts_files = _dir_to_files(ws.facts_dir.parent)
    docs_files = _dir_to_files(ws.docs_dir)
    app_head_files = {**_dir_to_files(ws.source_dir), "src/ingest/limits.rs": limits_head}
    source_patch = (
        "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "--- a/src/ingest/limits.rs\n"
        "+++ b/src/ingest/limits.rs\n" + git_unified_patch(limits_base, limits_head)
    )
    fake_gh = FakeThreeRepoGitHub()
    fake_gh.seed_commit("acme/register", facts_base_sha, facts_files, branch="feat/seed")
    fake_gh.seed_commit("acme/docs", docs_base_sha, docs_files, branch="main")
    fake_gh.seed_commit("acme/app", sha_merge, app_head_files, branch="main", diff_text=source_patch)
    fake_gh.seed_pr(
        "acme/app", 404, title="Large batch limit change", head_branch="feat/big", merge_commit_sha=sha_merge
    )
    fake_s3 = FakeSeaweedStorage()

    eval_calls: list[str] = []

    def counting_eval(cid: str, _text: str) -> tuple[VerdictKind, str]:
        eval_calls.append(cid)
        return VerdictKind.CONTRADICTED, "Limit changed."

    with patch.object(facts_limits, "MAX_INLINE_JUDGE_CLAIMS", 20):
        async with _e2e_temporal_stack(team, user, fake_gh, fake_s3, claim_evaluator=counting_eval):
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with Worker(
                    env.client,
                    task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                    workflows=[MergeCheckWorkflow],
                    activities=[run_merge_check_activity, tell_docs_check_waiters_activity],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    finished = await env.client.execute_workflow(
                        MergeCheckWorkflow.run,
                        MergeCheckInputs(
                            commit_sha=sha_merge, team_id=team.id, repository="acme/app", pull_request_number=404
                        ),
                        id=f"kw-e2e4-spill-{uuid4().hex}",
                        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                        execution_timeout=timedelta(minutes=5),
                    )
                    assert finished is not None and finished.status == "queued"

    assert len(eval_calls) == 20
    task = await asyncio.to_thread(lambda: Task.objects.get(team_id=team.id))
    run = await asyncio.to_thread(lambda: TaskRun.objects.get(task=task))
    assert isinstance(task.state, dict)
    stored_req = request_json.validate_python(task.state[REQUEST_STATE_KEY])
    assert stored_req.triaged_facts is not None
    assert stored_req.triaged_facts.judge_overflow_count == 15
    assert len(stored_req.triaged_facts.stale_claims) == 15
    assert len(stored_req.triaged_facts.contradicted_claims) == 20
    assert len(stored_req.triaged_facts.stale_facts) == 450

    sandbox_env = run.state["internal_sandbox_env"]
    triaged_ref = sandbox_env[FACTS_TRIAGED_STATE_ENV]
    assert triaged_ref.startswith("@/tmp/workspace/repos/acme/docs/.posthog/attachments/")
    assert len(triaged_ref) < 200
    assert len(json.dumps(sandbox_env).encode("utf-8")) < 1536

    spill_path = next(p for p in fake_s3.blobs if p.endswith("/facts-triaged-state.json"))
    spill_bytes = fake_s3.blobs[spill_path]
    assert len(spill_bytes) > facts_limits.MAX_TRIAGED_ENV_BYTES
    spill_artifact = next(a for a in run.artifacts if a["name"] == "facts-triaged-state.json")
    assert spill_artifact["id"] in run.state["pending_user_artifact_ids"]

    # Materialize the SeaweedFS payload at its sandbox path under tmp_path and verify CLI `@<path>` dereferencing
    rel_attachment = triaged_ref.removeprefix("@/tmp/workspace/repos/acme/docs/")
    local_spill = tmp_path / "sandbox-docs" / rel_attachment
    local_spill.parent.mkdir(parents=True, exist_ok=True)
    local_spill.write_bytes(spill_bytes)

    deref_env = {
        FACTS_PRODUCT_ENV: "sample-product",
        FACTS_REPO_DIR_ENV: str(ws.facts_dir.parent),
        "DOCS_REPO_DIR": str(ws.docs_dir),
        SOURCE_REPO_DIR_ENV: str(ws.source_dir),
        FACTS_TRIAGED_STATE_ENV: f"@{local_spill}",
    }
    query_res = run_cli(["query", "batch"], env=deref_env)
    assert query_res.exit_code == 0 and first_code in query_res.stdout

    parsed_ws = resolve_workspace(build_parser().parse_args(["query", "batch"]), env=deref_env)
    overlay_reg = load_register(
        parsed_ws.facts_dir,
        "sample-product",
        include_codes=False,
        include_claims=True,
        triaged_state_json=parsed_ws.triaged_state_json,
    )
    assert sum(1 for f in overlay_reg.facts.values() if f.state == FactState.STALE) == 450
    assert sum(1 for c in overlay_reg.claims.values() if c.state == ClaimState.STALE) == 15
    assert sum(1 for c in overlay_reg.claims.values() if c.state == ClaimState.CONTRADICTED) == 20


def _bound_fake_gh(fake_gh: FakeThreeRepoGitHub, owner: str = "acme") -> MagicMock:
    gh = MagicMock(spec=GitHubIntegration)
    gh.integration = SimpleNamespace(config={"account": {"name": owner}})
    gh.api_request.side_effect = lambda *a, **kw: fake_gh.api_request(gh, *a, **kw)
    gh._gh_graphql.side_effect = lambda *a, **kw: fake_gh.gh_graphql(gh, *a, **kw)
    gh.create_pull_request.side_effect = lambda *a, **kw: fake_gh.create_pull_request(gh, *a, **kw)
    gh.get_open_pull_request_for_head.side_effect = lambda *a, **kw: fake_gh.get_open_pull_request_for_head(
        gh, *a, **kw
    )
    gh.request_pull_request_reviews.side_effect = lambda *a, **kw: fake_gh.request_pull_request_reviews(gh, *a, **kw)
    gh.get_pull_request.side_effect = lambda *a, **kw: fake_gh.get_pull_request(gh, *a, **kw)
    return gh


def test_facts_only_merge_settle_rewinds_preview_retirement_and_reads_docs_repo(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "seed")
    facts_base_sha, docs_base_sha, sha_merge = "1" * 40, "2" * 40, "3" * 40
    facts_files = _dir_to_files(ws.facts_dir.parent)
    docs_files = _dir_to_files(ws.docs_dir)
    app_base_files = _dir_to_files(ws.source_dir)
    new_limits_rs = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
    removed_legacy_py = "# removed\n"
    app_head_files = {
        **app_base_files,
        "src/ingest/limits.rs": new_limits_rs,
        "products/sample_product/backend/legacy_sync.py": removed_legacy_py,
    }
    source_patch = (
        "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "--- a/src/ingest/limits.rs\n"
        "+++ b/src/ingest/limits.rs\n"
        + git_unified_patch(app_base_files["src/ingest/limits.rs"], new_limits_rs)
        + "diff --git a/products/sample_product/backend/legacy_sync.py b/products/sample_product/backend/legacy_sync.py\n"
        "--- a/products/sample_product/backend/legacy_sync.py\n"
        "+++ b/products/sample_product/backend/legacy_sync.py\n"
        + git_unified_patch(app_base_files["products/sample_product/backend/legacy_sync.py"], removed_legacy_py)
    )

    # Writer produces a facts_only / dispute-only staged change (zero docs edits; CLM-003 contested with no-fact)
    sb_facts = tmp_path / "sb-facts"
    sb_docs = tmp_path / "sb-docs"
    sb_src = tmp_path / "sb-src"
    _git_commit_repo(sb_facts, facts_files)
    sb_docs_base = _git_commit_repo(sb_docs, docs_files)
    for rel, content in app_head_files.items():
        dst = sb_src / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    sb_diff = tmp_path / "src.patch"
    sb_diff.write_text(source_patch, encoding="utf-8")
    triaged = TriagedFactsState(stale_facts=("PROD-API-F-0002",), gone_facts=("PROD-PY-F-0001",))
    triaged_json = json.dumps({"stale_facts": ["PROD-API-F-0002"], "gone_facts": ["PROD-PY-F-0001"]})
    cli_env = {
        FACTS_STAGE_ENV: "writer",
        FACTS_PRODUCT_ENV: "sample-product",
        FACTS_RUN_ID_ENV: "run-facts-only",
        FACTS_REPO_DIR_ENV: str(sb_facts),
        "DOCS_REPO_DIR": str(sb_docs),
        SOURCE_REPO_DIR_ENV: str(sb_src),
        FACTS_DOCS_BASE_ENV: sb_docs_base,
        FACTS_DIFF_ENV: str(sb_diff),
        FACTS_TRIAGED_STATE_ENV: triaged_json,
    }
    _run_writer_cli_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        cli_env,
    )
    _run_writer_cli_json(["retire", "PROD-PY-F-0001", "--reason", "Legacy sync removed."], cli_env)
    _run_writer_cli_json(
        [
            "bind",
            "contents/docs/sample-product/overview.mdx",
            "--claim",
            "CLM-003",
            "--prose",
            "spec#legacy-migration",
            "--why",
            "Legacy migration note remains relevant.",
        ],
        cli_env,
    )
    _run_writer_cli_json(
        [
            "contest",
            "no-fact",
            "--target",
            "CLM-003",
            "--why",
            "Legacy migration note remains relevant without a code pin.",
        ],
        cli_env,
    )
    _run_writer_cli_json(["export", "--out", str(sb_facts / ".git/facts-change.json")], cli_env)
    raw_facts = (sb_facts / ".git/facts-change.json").read_bytes()

    fake_gh = FakeThreeRepoGitHub()
    fake_gh.seed_commit("acme/register", facts_base_sha, facts_files, branch="feat/seed")
    fake_gh.seed_commit("acme/docs", docs_base_sha, docs_files, branch="main")
    fake_gh.seed_commit("acme/app", sha_merge, app_head_files, branch="main", diff_text=source_patch)
    gh = _bound_fake_gh(fake_gh)

    task_id = UUID("00000000-0000-0000-0000-000000000601")
    run_id = UUID("00000000-0000-0000-0000-000000000602")
    req = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        source_url="https://github.com/acme/app/pull/601",
        evidence="Facts-only update.",
        change_kind=DocsChangeKind.UPDATE,
        suggested_page_urls=("https://posthog.com/docs/sample-product/overview",),
        trigger_instructions="",
        dedupe_id="knowledge_writer:pull_request:601",
        source_repository="acme/app",
        source_commit_sha=sha_merge,
        source_author_login="dev-author",
        product_slug="sample-product",
        facts_base_sha=facts_base_sha,
        facts_branch="feat/seed",
        triaged_facts=triaged,
    )
    state_store: dict[str, object] = {
        REQUEST_STATE_KEY: request_json.dump_python(req, mode="json"),
        SOURCE_CHANGE_STATE_KEY: {"repository": "acme/app", "commit_sha": sha_merge, "author_login": "dev-author"},
        PRODUCT_SLUG_STATE_KEY: "sample-product",
        FACTS_BASE_SHA_STATE_KEY: facts_base_sha,
        FACTS_BASE_BRANCH_STATE_KEY: "feat/seed",
        FACTS_HEAD_BRANCH_STATE_KEY: "knowledge-writer/facts-sample-product-601",
        BASE_SHA_STATE_KEY: docs_base_sha,
        HEAD_BRANCH_STATE_KEY: "knowledge-writer/docs-601",
    }
    blobs = {"s3://runs/602/facts-change.json": raw_facts}
    run_dto = MagicMock(spec=TaskRunDTO)
    run_dto.id = run_id
    run_dto.task_id = task_id
    run_dto.artifacts = [
        {
            "name": FACTS_CHANGE_ARTIFACT_NAME,
            "type": "output",
            "source": "agent_output",
            "storage_path": "s3://runs/602/facts-change.json",
            "size_bytes": len(raw_facts),
            "uploaded_at": "2026-12-03T00:00:00Z",
        }
    ]
    writer_cfg = _sample_writer_cfg()
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")

    def fake_update(_tid: UUID, _tm: int, key: str, fn: Callable[[object], tuple[object, object]]) -> object:
        state_store[key], res = fn(state_store.get(key))
        return res

    def fake_match(**kwargs: object) -> tuple[UUID, dict[str, object]] | None:
        cur = state_store.get(STAGED_FACTS_CHANGE_STATE_KEY)
        if isinstance(cur, dict) and cur.get("settled") is False:
            entry_match = kwargs.get("entry_match")
            if isinstance(entry_match, Mapping) and all(cur.get(k) == v for k, v in entry_match.items()):
                return task_id, cur
        return None

    with (
        override_settings(GITHUB_APP_SLUG="posthog-app"),
        patch("posthog.storage.object_storage.head_object", return_value={"ContentLength": len(raw_facts)}),
        patch("products.knowledge_writer.backend.settings.writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch.object(facts_publish.Team.objects, "get", return_value=fake_team),
        patch.object(facts_settle.Team.objects, "get", return_value=fake_team),
        patch.object(facts_publish, "docs_github", return_value=gh),
        patch.object(facts_publish, "source_github", return_value=gh),
        patch.object(facts_publish, "open_pull_requests_flag_state", return_value=True),
        patch.object(facts_publish, "author_opt_in_state", return_value=True),
        patch.object(facts_settle, "docs_github", return_value=gh),
        patch.object(facts_settle, "source_github", return_value=gh),
        patch.object(tasks_facade, "read_task_state_entry", side_effect=lambda _t, _tm, k: state_store.get(k)),
        patch.object(tasks_facade, "update_task_state_entry", side_effect=fake_update),
        patch.object(tasks_facade, "find_owner_origin_task_with_state_match", side_effect=fake_match),
        patch.object(
            tasks_facade,
            "read_task_run_artifact",
            side_effect=lambda _r, _t, _tm, storage_path: (blobs[storage_path], {}, None),
        ),
    ):
        pub_res = publish_two_repo_change(run_dto, team_id=2, writer=writer_cfg, facts_repository="acme/register")
        assert pub_res.stage == "published"
        assert pub_res.docs_pull_request is None and pub_res.facts_pull_request is not None
        facts_pr_num = pub_res.facts_pull_request.number
        ptr = staged_facts_pointer_json.validate_python(state_store[STAGED_FACTS_CHANGE_STATE_KEY])
        assert ptr.docs_repository == "acme/register"
        assert ptr.docs_pull_request_number == facts_pr_num

        # Simulate merging the facts_only preview PR directly into acme/register@feat/seed
        preview_files = fake_gh.branch_files("acme/register", "knowledge-writer/facts-sample-product-601")
        facts_merge_sha = "7" * 40
        fake_gh.mark_pr_merged(
            "acme/register", facts_pr_num, merge_commit_sha=facts_merge_sha, merged_files=preview_files
        )

        # Settle using real prepare_merged_settle_workspace (no workspace_fn stub!)
        settle_out = settle_derived_register_if_staged(
            2, "acme/register", facts_pr_num, merged=True, merge_commit_sha=facts_merge_sha
        )

    assert settle_out is not None and settle_out.outcome == SettleOutcome.MERGED
    assert settle_out.skipped == ()
    settle_branch = f"knowledge-writer/facts-settle-sample-product-pr{facts_pr_num}"
    settled_files = fake_gh.branch_files("acme/register", settle_branch)
    assert not any("facts-runs/" in path for path in settled_files)
    verify_dir = tmp_path / "settled-facts-only"
    for rel, content in settled_files.items():
        dst = verify_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    settled_reg = load_register(verify_dir / "facts", "sample-product")
    assert settled_reg.facts["PROD-API-F-0002"].state == FactState.FRESH
    assert "PROD-PY-F-0001" not in settled_reg.facts
    assert "PROD-PY-F-0001" in settled_reg.retired
    assert settled_reg.claims["CLM-003"].state == ClaimState.UNVERIFIED
    assert settled_reg.claims["CLM-003"].exception == "no-fact"


def test_collect_staged_source_paths_prioritizes_staged_pins_over_wide_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(ws.facts_dir, "sample-product", include_codes=True, include_claims=True)
    staged_path = tmp_path / "staged.json"
    staged_path.write_text(
        json.dumps(
            {
                "version": 1,
                "product": "sample-product",
                "run_id": "run-wide",
                "branch_outcome": "facts_and_docs",
                "staged": {
                    "proposed": [],
                    "updating": [
                        {
                            "code": "PROD-API-F-0002",
                            "prevState": "stale",
                            "prevSummary": "old",
                            "prevPins": [
                                {
                                    "repo": "app",
                                    "path": "src/ingest/limits.rs",
                                    "symbol": "MAX_BATCH_BYTES",
                                    "commit": "a" * 40,
                                    "md5": "0" * 32,
                                    "quote": "old",
                                }
                            ],
                            "summary": "new",
                            "pins": [
                                {
                                    "repo": "app",
                                    "path": "src/ingest/limits.rs",
                                    "symbol": "MAX_BATCH_BYTES",
                                    "commit": "b" * 40,
                                    "md5": "1" * 32,
                                    "quote": "new",
                                }
                            ],
                        }
                    ],
                    "retired": [
                        {
                            "code": "PROD-PY-F-0001",
                            "prevState": "gone",
                            "reason": "removed",
                            "prevPins": [
                                {
                                    "repo": "app",
                                    "path": "products/sample_product/backend/legacy_sync.py",
                                    "symbol": "list_legacy_syncs",
                                    "commit": "a" * 40,
                                    "md5": "0" * 32,
                                    "quote": "def list_legacy_syncs",
                                }
                            ],
                        }
                    ],
                    "bindings": [],
                    "contradicted_claims": [],
                },
                "files": [],
            }
        ),
        encoding="utf-8",
    )
    staged = load_staged_change(staged_path)
    wide_diff = {f"unrelated/dir/file_{idx:03d}.py": "@@ -1 +1 @@\n+x\n" for idx in range(250)}
    wide_diff["src/ingest/limits.rs"] = "@@ -1 +1 @@\n+x\n"
    selected = facts_verify._collect_staged_source_paths(register, staged, wide_diff)
    assert len(selected) <= facts_limits.MAX_PRECHECK_SOURCE_FILES
    assert selected[0] == "src/ingest/limits.rs"
    assert "products/sample_product/backend/legacy_sync.py" in selected[:2]
    assert not any(p.startswith("unrelated/") for p in selected)


def test_derived_merge_precheck_fetches_and_materializes_untouched_copinned_files(tmp_path: Path) -> None:
    fake_team = SimpleNamespace(id=2)
    ws = given_workspace(tmp_path)
    helper_text = "pub fn helper_check() -> bool {\n    true\n}\n"
    (ws.source_dir / "src/ingest/validator_helper.rs").write_text(helper_text, encoding="utf-8")
    api_path = ws.facts_dir / "facts/sample-product/api.jsonl"
    rows = [json.loads(line) for line in api_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # Real JSONL multi-pin fact: two rows sharing the same fact_code across two source files
    rows.append(
        make_fact_row(
            product="sample-product",
            fact_idx=len(rows),
            fact_code="PROD-API-F-0001",
            path="src/ingest/validator_helper.rs",
            symbol="helper_check",
            claim="Validates $batch_item properties before ingestion.",
            quote="pub fn helper_check() -> bool {",
            slice_text=helper_text,
        )
    )
    api_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    orig_validator = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")
    bumped_validator = orig_validator + "\n// harmless comment outside symbol\n"
    new_sha = "d" * 40
    writer_cfg = _sample_writer_cfg()
    prod = RegisteredProduct(
        slug="sample-product",
        prefix="PROD",
        docs_roots=("contents/docs/sample-product",),
        repo_prefixes={"acme/app": ("src/ingest/",)},
    )
    fetched_paths: list[tuple[str, ...]] = []

    def stub_source_reader(_gh: GitHubIntegration, _repo: str, _sha: str, paths: Sequence[str]) -> dict[str, str]:
        fetched_paths.append(tuple(paths))
        all_files = {
            "src/ingest/validator.rs": bumped_validator,
            "src/ingest/validator_helper.rs": helper_text,
        }
        return {p: all_files[p] for p in paths if p in all_files}

    @contextmanager
    def stub_materialize(
        _gh: GitHubIntegration, _repo: str, _sha: str, _slug: str
    ) -> Iterator[tuple[Path, dict[str, bytes]]]:
        yield ws.facts_dir.parent, {}

    def stub_publish(*_args: object) -> WriterPullRequest:
        return WriterPullRequest(number=71, url="https://github.com/acme/register/pull/71", head_branch="kw/refresh")

    def stub_submit(_inputs: merge_workflow.MergeCheckInputs, verdict: AdapterVerdict) -> FinishedDocsCheck:
        assert verdict.needs_docs is False
        assert verdict.reason == "derived_facts_tip_bump_only"
        return FinishedDocsCheck(status="no_docs", failure_reason=None, pull_request_url=None, reason=verdict.reason)

    diff_map = {"src/ingest/validator.rs": "@@ -1,4 +1,5 @@\n+// harmless comment outside symbol\n"}
    with (
        patch.object(merge_workflow, "writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch.object(merge_workflow.Team.objects, "get", return_value=fake_team),
        patch.object(merge_workflow, "docs_github", return_value=MagicMock(spec=GitHubIntegration)),
        patch.object(merge_workflow, "read_diff_by_path", return_value=diff_map),
        patch.object(merge_workflow, "submit_verdict", side_effect=stub_submit),
    ):
        finished = merge_workflow.derived_merge_precheck(
            merge_workflow.MergeCheckInputs(
                commit_sha=new_sha, team_id=2, repository="acme/app", pull_request_number=78
            ),
            LandedChange(repository="acme/app", after=new_sha, pull_request_number=78),
            MagicMock(spec=GitHubIntegration),
            scopes_fn=lambda _g, _r, _b: RemoteProductScopes(
                facts_base_sha="base0001", repo_key="app", products=(prod,)
            ),
            materialize_fn=stub_materialize,
            publish_fn=stub_publish,
            source_reader_fn=stub_source_reader,
        )

    assert finished is not None and finished.status == "no_docs"
    assert fetched_paths == [("src/ingest/validator.rs", "src/ingest/validator_helper.rs")]


def test_publish_refuses_run_id_mismatch_and_tampered_facts_only_raw_blobs(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "seed")
    facts_base_sha, docs_base_sha, sha_merge = "1" * 40, "2" * 40, "3" * 40
    facts_files = _dir_to_files(ws.facts_dir.parent)
    docs_files = _dir_to_files(ws.docs_dir)
    app_base_files = _dir_to_files(ws.source_dir)
    new_limits_rs = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
    app_head_files = {**app_base_files, "src/ingest/limits.rs": new_limits_rs}
    source_patch = (
        "diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n"
        "--- a/src/ingest/limits.rs\n"
        "+++ b/src/ingest/limits.rs\n" + git_unified_patch(app_base_files["src/ingest/limits.rs"], new_limits_rs)
    )

    sb_facts = tmp_path / "sb-facts"
    sb_docs = tmp_path / "sb-docs"
    sb_src = tmp_path / "sb-src"
    _git_commit_repo(sb_facts, facts_files)
    sb_docs_base = _git_commit_repo(sb_docs, docs_files)
    for rel, content in app_head_files.items():
        dst = sb_src / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    sb_diff = tmp_path / "src.patch"
    sb_diff.write_text(source_patch, encoding="utf-8")
    triaged = TriagedFactsState(stale_facts=("PROD-API-F-0002",))
    cli_env = {
        FACTS_STAGE_ENV: "writer",
        FACTS_PRODUCT_ENV: "sample-product",
        FACTS_RUN_ID_ENV: "run-expected-1",
        FACTS_REPO_DIR_ENV: str(sb_facts),
        "DOCS_REPO_DIR": str(sb_docs),
        SOURCE_REPO_DIR_ENV: str(sb_src),
        FACTS_DOCS_BASE_ENV: sb_docs_base,
        FACTS_DIFF_ENV: str(sb_diff),
        FACTS_TRIAGED_STATE_ENV: json.dumps({"stale_facts": ["PROD-API-F-0002"]}),
    }
    _run_writer_cli_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        cli_env,
    )
    _run_writer_cli_json(["export", "--out", str(sb_facts / ".git/facts-change.json")], cli_env)
    clean_facts_obj = json.loads((sb_facts / ".git/facts-change.json").read_bytes())

    # Tamper an untouched fact row inside the raw api.jsonl blob while keeping staged clean
    tampered_obj = json.loads(json.dumps(clean_facts_obj))
    for file_entry in tampered_obj["files"]:
        if file_entry["path"] == "facts/facts/sample-product/api.jsonl":
            raw_jsonl = base64.b64decode(file_entry["content_b64"]).decode("utf-8")
            tampered_jsonl = raw_jsonl.replace("Validates $batch_item", "TAMPERED untouched fact")
            file_entry["content_b64"] = base64.b64encode(tampered_jsonl.encode("utf-8")).decode("ascii")
            file_entry["patch"] = git_unified_patch(facts_files["facts/facts/sample-product/api.jsonl"], tampered_jsonl)
    tampered_bytes = json.dumps(tampered_obj).encode("utf-8")

    mismatch_obj = json.loads(json.dumps(clean_facts_obj))
    mismatch_obj["run_id"] = "run-other-99"
    mismatch_bytes = json.dumps(mismatch_obj).encode("utf-8")

    fake_gh = FakeThreeRepoGitHub()
    fake_gh.seed_commit("acme/register", facts_base_sha, facts_files, branch="feat/seed")
    fake_gh.seed_commit("acme/docs", docs_base_sha, docs_files, branch="main")
    fake_gh.seed_commit("acme/app", sha_merge, app_head_files, branch="main", diff_text=source_patch)
    gh = _bound_fake_gh(fake_gh)

    writer_cfg = _sample_writer_cfg()
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")
    req = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        source_url="https://github.com/acme/app/pull/701",
        evidence="Facts-only tamper check.",
        change_kind=DocsChangeKind.UPDATE,
        suggested_page_urls=("https://posthog.com/docs/sample-product/overview",),
        trigger_instructions="",
        dedupe_id="knowledge_writer:pull_request:701",
        source_repository="acme/app",
        source_commit_sha=sha_merge,
        source_author_login="dev-author",
        product_slug="sample-product",
        facts_base_sha=facts_base_sha,
        facts_branch="feat/seed",
        triaged_facts=triaged,
    )

    def _run_publish_with_blob(raw_blob: bytes, expected_run_id: str) -> facts_publish.TwoRepoPublishResult:
        task_id = UUID("00000000-0000-0000-0000-000000000701")
        run_id = UUID("00000000-0000-0000-0000-000000000702")
        state_store: dict[str, object] = {
            REQUEST_STATE_KEY: request_json.dump_python(req, mode="json"),
            SOURCE_CHANGE_STATE_KEY: {"repository": "acme/app", "commit_sha": sha_merge, "author_login": "dev-author"},
            PRODUCT_SLUG_STATE_KEY: "sample-product",
            FACTS_BASE_SHA_STATE_KEY: facts_base_sha,
            FACTS_BASE_BRANCH_STATE_KEY: "feat/seed",
            FACTS_HEAD_BRANCH_STATE_KEY: "knowledge-writer/facts-sample-product-701",
            FACTS_RUN_ID_STATE_KEY: expected_run_id,
            BASE_SHA_STATE_KEY: docs_base_sha,
            HEAD_BRANCH_STATE_KEY: "knowledge-writer/docs-701",
        }
        run_dto = MagicMock(spec=TaskRunDTO)
        run_dto.id = run_id
        run_dto.task_id = task_id
        run_dto.artifacts = [
            {
                "name": FACTS_CHANGE_ARTIFACT_NAME,
                "type": "output",
                "source": "agent_output",
                "storage_path": "s3://runs/702/facts-change.json",
                "size_bytes": len(raw_blob),
                "uploaded_at": "2026-12-03T00:00:00Z",
            }
        ]

        def fake_update(_tid: UUID, _tm: int, key: str, fn: Callable[[object], tuple[object, object]]) -> object:
            state_store[key], res = fn(state_store.get(key))
            return res

        with (
            override_settings(GITHUB_APP_SLUG="posthog-app"),
            patch("posthog.storage.object_storage.head_object", return_value={"ContentLength": len(raw_blob)}),
            patch.object(facts_publish.Team.objects, "get", return_value=fake_team),
            patch.object(facts_publish, "docs_github", return_value=gh),
            patch.object(facts_publish, "source_github", return_value=gh),
            patch.object(facts_publish, "open_pull_requests_flag_state", return_value=True),
            patch.object(facts_publish, "author_opt_in_state", return_value=True),
            patch.object(tasks_facade, "read_task_state_entry", side_effect=lambda _t, _tm, k: state_store.get(k)),
            patch.object(tasks_facade, "update_task_state_entry", side_effect=fake_update),
            patch.object(tasks_facade, "read_task_run_artifact", return_value=(raw_blob, {}, None)),
        ):
            return publish_two_repo_change(run_dto, team_id=2, writer=writer_cfg, facts_repository="acme/register")

    mismatch_res = _run_publish_with_blob(mismatch_bytes, "run-expected-1")
    assert mismatch_res.stage == "refused"
    assert mismatch_res.refusal == "run_id_mismatch"

    tampered_res = _run_publish_with_blob(tampered_bytes, "run-expected-1")
    assert tampered_res.stage == "refused"
    assert tampered_res.refusal == "tampered_facts_files"

    # Also refuse tampering facts/repos.yml while staged stays clean
    tampered_repos_obj = json.loads(json.dumps(clean_facts_obj))
    evil_repos = facts_files["facts/repos.yml"].replace("acme/app", "evil/app")
    tampered_repos_obj["files"].append(
        {
            "path": "facts/repos.yml",
            "status": "modified",
            "content_b64": base64.b64encode(evil_repos.encode("utf-8")).decode("ascii"),
            "patch": git_unified_patch(facts_files["facts/repos.yml"], evil_repos),
        }
    )
    tampered_repos_res = _run_publish_with_blob(json.dumps(tampered_repos_obj).encode("utf-8"), "run-expected-1")
    assert tampered_repos_res.stage == "refused"
    assert tampered_repos_res.refusal == "tampered_facts_files"
    assert fake_gh.prs == {}


def test_prepare_merged_settle_workspace_refuses_traversal_run_id(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    staged_path = tmp_path / "staged.json"
    staged_path.write_text(
        json.dumps({"version": 1, "product": "sample-product", "run_id": "run-1", "files": []}),
        encoding="utf-8",
    )
    staged = load_staged_change(staged_path)
    for bad_id in ("/etc/target", "../../escape"):
        with pytest.raises(FactsChangeRefused, match="invalid_run_id"):
            with facts_verify.prepare_merged_settle_workspace(
                facts_dir=ws.facts_dir,
                staged=staged,
                product_slug="sample-product",
                run_id=bad_id,
                docs_gh=None,
                docs_repository="acme/docs",
                merge_commit_sha=None,
                source_gh=None,
                source_repository=None,
                source_commit_sha=None,
                triaged_facts=None,
            ):
                pass


def test_derived_merge_precheck_iterates_all_matched_products(tmp_path: Path) -> None:
    fake_team = SimpleNamespace(id=2)
    ws = given_workspace(tmp_path)
    _seed_cross_product_workspace(ws)
    writer_cfg = _sample_writer_cfg()
    prod_a = RegisteredProduct(
        slug="sample-product",
        prefix="PROD",
        docs_roots=("contents/docs/sample-product",),
        repo_prefixes={"acme/app": ("src/ingest/",)},
    )
    prod_b = RegisteredProduct(
        slug="billing",
        prefix="BIL",
        docs_roots=("contents/docs/billing",),
        repo_prefixes={"acme/app": ("src/billing/",)},
    )
    materialized_slugs: list[str] = []
    submitted_products: list[str | None] = []

    @contextmanager
    def stub_materialize(
        _gh: GitHubIntegration, _repo: str, _sha: str, slug: str
    ) -> Iterator[tuple[Path, dict[str, bytes]]]:
        materialized_slugs.append(slug)
        yield ws.facts_dir.parent, {}

    def stub_submit(_inputs: merge_workflow.MergeCheckInputs, verdict: AdapterVerdict) -> FinishedDocsCheck:
        submitted_products.append(verdict.request.product_slug if verdict.request else None)
        return FinishedDocsCheck(status="started", failure_reason=None, pull_request_url=None, reason=verdict.reason)

    diff_map = {
        "src/ingest/limits.rs": "@@ -1 +1 @@\n-pub const MAX_BATCH_BYTES: usize = 5_000_000;\n+pub const MAX_BATCH_BYTES: usize = 12_000_000;\n",
        "src/billing/meter.rs": "@@ -1 +1 @@\n-pub fn record_batch_units() {}\n+pub fn record_batch_units() { /* changed */ }\n",
    }
    source_files = {
        "src/ingest/limits.rs": "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n",
        "src/billing/meter.rs": "pub fn record_batch_units() { /* changed */ }\n",
    }
    with (
        patch.object(merge_workflow, "writer_settings", return_value=writer_cfg),
        patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=True),
        patch.object(merge_workflow.Team.objects, "get", return_value=fake_team),
        patch.object(merge_workflow, "docs_github", return_value=MagicMock(spec=GitHubIntegration)),
        patch.object(merge_workflow, "read_diff_by_path", return_value=diff_map),
        patch.object(
            merge_workflow,
            "read_pull_request",
            return_value={"title": "Multi-product change", "user": {"login": "octo-dev"}},
        ),
        patch.object(merge_workflow, "submit_verdict", side_effect=stub_submit),
    ):
        finished = merge_workflow.derived_merge_precheck(
            merge_workflow.MergeCheckInputs(
                commit_sha="e" * 40, team_id=2, repository="acme/app", pull_request_number=99
            ),
            LandedChange(repository="acme/app", after="e" * 40, pull_request_number=99),
            MagicMock(spec=GitHubIntegration),
            scopes_fn=lambda _g, _r, _b: RemoteProductScopes(
                facts_base_sha="base0001", repo_key="app", products=(prod_a, prod_b)
            ),
            materialize_fn=stub_materialize,
            publish_fn=lambda *_a: WriterPullRequest(
                number=88, url="https://github.com/acme/register/pull/88", head_branch="kw/bubble"
            ),
            source_reader_fn=lambda _g, _r, _c, paths: {p: source_files[p] for p in paths if p in source_files},
            claim_evaluator=lambda _cid, _text: (VerdictKind.CONTRADICTED, "Changed."),
        )

    assert finished is not None and finished.status == "started"
    assert materialized_slugs == ["sample-product", "billing"]
    assert submitted_products == ["sample-product", "billing"]
