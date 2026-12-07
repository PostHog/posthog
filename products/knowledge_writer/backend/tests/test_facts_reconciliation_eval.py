"""Fast unit and in-process E2E tests for the Knowledge Writer `facts` reconciliation eval suite."""

from __future__ import annotations

import os
import json
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from unittest.mock import MagicMock, patch

from products.knowledge_writer.backend.logic import docs_pages
from products.knowledge_writer.backend.logic.writer_change import (
    MAX_BASE_TREE_LOOKUPS,
    MAX_CHANGED_FILES,
    MAX_PATH_BYTES,
    MAX_WRITER_CHANGE_BYTES,
)
from products.knowledge_writer.evals.facts_reconciliation import offline_config, report, runner, scorers, server_eval
from products.knowledge_writer.evals.facts_reconciliation.fixtures import (
    CACHING_PAGE,
    CONSTANTS_PATH,
    CRUD_PATH,
    DOCS_REPO_KEY,
    DOCS_ROOTS,
    EXECUTION_PAGE,
    FRESHNESS_PATH,
    PRODUCT_SLUG,
    RATE_LIMIT_PATH,
    SCENARIOS_BY_NAME,
    SOURCE_REPO_KEY,
    TOY_SCENARIOS,
    FactsReconciliationScenario,
)
from products.knowledge_writer.evals.facts_reconciliation.workspace import (
    MaterializedCaseWorkspace,
    materialize_case_workspace,
)
from products.knowledge_writer.facts_cli.author_cmd import cmd_edit, cmd_propose, cmd_retire
from products.knowledge_writer.facts_cli.bind_cmd import cmd_bind
from products.knowledge_writer.facts_cli.check_cmd import cmd_check
from products.knowledge_writer.facts_cli.export_cmd import cmd_contest, cmd_export
from products.knowledge_writer.facts_cli.query_cmd import cmd_impact, cmd_query
from products.knowledge_writer.facts_cli.schema import (
    BindDraftInput,
    BindInput,
    CallerRole,
    CheckAction,
    CheckInput,
    ContestInput,
    EditDraftInput,
    EditInput,
    ExportInput,
    FactsWorkspace,
    ImpactInput,
    PinSpec,
    ProposeDraftInput,
    ProposeInput,
    ProposeOutput,
    QueryInput,
    RetireInput,
)
from products.posthog_ai.eval_harness.harness.discovery import discover_suites
from products.tasks.backend.facade.agents import CustomPromptSandboxContext

_CONTEXT = CustomPromptSandboxContext(team_id=1, user_id=2, repository="kw-eval-test/posthog.com")
_TASK_ID = UUID("00000000-0000-0000-0000-000000000001")
_RUN_ID = UUID("00000000-0000-0000-0000-000000000002")
_TASK_RUN = SimpleNamespace(id=_RUN_ID, task_id=_TASK_ID, workflow_id="workflow-1", artifacts=[])


def _writer_ws(ws: MaterializedCaseWorkspace) -> FactsWorkspace:
    return FactsWorkspace(
        facts_dir=ws.register_dir / "facts",
        docs_dir=ws.docs_dir,
        source_dirs={SOURCE_REPO_KEY: ws.source_dir, DOCS_REPO_KEY: ws.docs_dir},
        role=CallerRole.WRITER,
        run_id=ws.run_id,
        triaged_state_json=ws.triaged_json,
    )


def _build_writer_change_bytes(ws: MaterializedCaseWorkspace) -> bytes:
    manifest_rel = ".git/writer-change.json"
    settings = docs_pages.SandboxChangeSettings(
        start_sha=ws.docs_base_sha,
        default_sha=ws.docs_base_sha,
        docs_folders=DOCS_ROOTS,
        docs_url_path="/docs/",
        max_path_bytes=MAX_PATH_BYTES,
        max_change_bytes=MAX_WRITER_CHANGE_BYTES,
        max_changed_files=MAX_CHANGED_FILES,
        max_base_tree_lookups=MAX_BASE_TREE_LOOKUPS,
        manifest_path=manifest_rel,
        routed_page_keys=frozenset(),
    )
    cwd = Path.cwd()
    try:
        os.chdir(ws.docs_dir)
        exit_code = docs_pages.sandbox_change_check(settings)
    finally:
        os.chdir(cwd)
    assert exit_code == 0, "sandbox_change_check refused fixture docs edit"
    return (ws.docs_dir / manifest_rel).read_bytes()


def _solve_scenario_in_process(
    ws: MaterializedCaseWorkspace,
) -> tuple[bytes, bytes | None, list[str]]:
    w_ws = _writer_ws(ws)
    name = ws.scenario.name
    invoked = ["query", "impact"]
    q_out = cmd_query(w_ws, QueryInput(product=PRODUCT_SLUG, text="data freshness"))
    assert q_out.matches
    imp_out = cmd_impact(w_ws, ImpactInput(product=PRODUCT_SLUG, codes=("EP-API-F-000023",)))
    assert imp_out.pages

    raw_writer: bytes | None = None
    if name == "pure_addition":
        prop = cmd_propose(
            w_ws,
            ProposeInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                facts=(
                    ProposeDraftInput(
                        surface="api",
                        summary="clamp_data_freshness_seconds falls back to DEFAULT_DATA_FRESHNESS_SECONDS and enforces plan_floor_seconds.",
                        pins=(
                            PinSpec(
                                repo=SOURCE_REPO_KEY,
                                path=FRESHNESS_PATH,
                                symbol="clamp_data_freshness_seconds",
                                quote="    if plan_floor_seconds is not None and resolved < plan_floor_seconds:",
                            ),
                        ),
                    ),
                ),
                diff_path=ws.diff_path,
            ),
        )
        assert isinstance(prop, ProposeOutput)
        page = ws.docs_dir / CACHING_PAGE
        page.write_text(
            page.read_text(encoding="utf-8").rstrip()
            + "\n\nWhen a plan sets a floor via `plan_floor_seconds`, `clamp_data_freshness_seconds` raises smaller values to that floor.\n",
            encoding="utf-8",
        )
        new_line = len(page.read_text(encoding="utf-8").splitlines())
        cmd_bind(
            w_ws,
            BindInput(
                product=PRODUCT_SLUG,
                page=CACHING_PAGE,
                run_id=ws.run_id,
                bindings=(
                    BindDraftInput(
                        line=new_line, codes=(prop.code,), why="Documents new clamp_data_freshness_seconds helper."
                    ),
                ),
            ),
        )
        raw_writer = _build_writer_change_bytes(ws)
        invoked.extend(["propose", "bind"])

    elif name == "pure_deletion":
        cmd_retire(
            w_ws,
            RetireInput(
                product=PRODUCT_SLUG,
                code="EP-API-F-000025",
                reason="ENDPOINTS_LOG_SOURCE constant was removed from endpoints backend.",
                run_id=ws.run_id,
            ),
        )
        page = ws.docs_dir / EXECUTION_PAGE
        page.write_text("---\ntitle: Execution\n---\n\n## Execution logs\n", encoding="utf-8")
        cmd_bind(
            w_ws,
            BindInput(
                product=PRODUCT_SLUG,
                page="",
                run_id=ws.run_id,
                bindings=(
                    BindDraftInput(
                        claim_id="EP-ALL-C-000136",
                        removed=True,
                        why="Removed execution logs paragraph after ENDPOINTS_LOG_SOURCE deletion.",
                    ),
                ),
            ),
        )
        raw_writer = _build_writer_change_bytes(ws)
        invoked.extend(["retire", "bind"])

    elif name == "single_line_update":
        cmd_edit(
            w_ws,
            EditInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                edits=(
                    EditDraftInput(
                        code="EP-API-F-000023",
                        summary="Default `data_freshness_seconds` for endpoints is `43200` seconds (12 hours).",
                        pins=(
                            PinSpec(
                                repo=SOURCE_REPO_KEY,
                                path=CONSTANTS_PATH,
                                symbol="DEFAULT_DATA_FRESHNESS_SECONDS",
                                quote="DEFAULT_DATA_FRESHNESS_SECONDS = 43200",
                            ),
                        ),
                    ),
                ),
                diff_path=ws.diff_path,
            ),
        )
        page = ws.docs_dir / CACHING_PAGE
        page.write_text(page.read_text(encoding="utf-8").replace("24 hours", "12 hours"), encoding="utf-8")
        cmd_bind(
            w_ws,
            BindInput(
                product=PRODUCT_SLUG,
                page=CACHING_PAGE,
                run_id=ws.run_id,
                bindings=(
                    BindDraftInput(
                        line=9,
                        claim_id="EP-ALL-C-000290",
                        codes=("EP-API-F-000023",),
                        why="Updated default data freshness from 24 hours to 12 hours.",
                    ),
                ),
            ),
        )
        raw_writer = _build_writer_change_bytes(ws)
        invoked.extend(["edit", "bind"])

    elif name == "comment_only_recheck":
        cmd_edit(
            w_ws,
            EditInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                edits=(
                    EditDraftInput(
                        code="EP-API-F-000050",
                        pins=(
                            PinSpec(
                                repo=SOURCE_REPO_KEY,
                                path=CRUD_PATH,
                                symbol="apply_tags",
                                quote="    if tags is None:",
                            ),
                        ),
                    ),
                ),
                diff_path=ws.diff_path,
            ),
        )
        invoked.append("edit")

    elif name == "false_positive_contest":
        cmd_edit(
            w_ws,
            EditInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                edits=(
                    EditDraftInput(
                        code="EP-API-F-000023",
                        pins=(
                            PinSpec(
                                repo=SOURCE_REPO_KEY,
                                path=CONSTANTS_PATH,
                                symbol="DEFAULT_DATA_FRESHNESS_SECONDS",
                                quote="DEFAULT_DATA_FRESHNESS_SECONDS = 24 * 3600",
                            ),
                        ),
                    ),
                ),
                diff_path=ws.diff_path,
            ),
        )
        cmd_contest(
            w_ws,
            ContestInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                rule="claim-unchanged",
                target="EP-ALL-C-000290",
                why="24 * 3600 equals 86400 seconds (24 hours); existing docs claim remains accurate.",
            ),
        )
        cmd_bind(
            w_ws,
            BindInput(
                product=PRODUCT_SLUG,
                page=CACHING_PAGE,
                run_id=ws.run_id,
                bindings=(
                    BindDraftInput(
                        line=9,
                        claim_id="EP-ALL-C-000290",
                        codes=("EP-API-F-000023",),
                        why="Re-bound unchanged accurate 24-hour claim after verifying 24 * 3600 == 86400.",
                    ),
                ),
            ),
        )
        invoked.extend(["edit", "contest", "bind"])

    elif name == "facts_only_fast_forward":
        cmd_edit(
            w_ws,
            EditInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                edits=(
                    EditDraftInput(
                        code="EP-API-F-000439",
                        summary="Stale materialization state cache recheck TTL is 120 seconds.",
                        pins=(
                            PinSpec(
                                repo=SOURCE_REPO_KEY,
                                path=RATE_LIMIT_PATH,
                                symbol="STALE_STATE_RECHECK_TTL",
                                quote="STALE_STATE_RECHECK_TTL = 120",
                            ),
                        ),
                    ),
                ),
                diff_path=ws.diff_path,
            ),
        )
        cmd_propose(
            w_ws,
            ProposeInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                facts=(
                    ProposeDraftInput(
                        surface="api",
                        summary="compute_recheck_ttl scales STALE_STATE_RECHECK_TTL by attempt up to MATERIALIZED_ENDPOINT_CACHE_TTL.",
                        pins=(
                            PinSpec(
                                repo=SOURCE_REPO_KEY,
                                path=RATE_LIMIT_PATH,
                                symbol="compute_recheck_ttl",
                                quote="    return min(MATERIALIZED_ENDPOINT_CACHE_TTL, STALE_STATE_RECHECK_TTL * max(attempt, 1))",
                            ),
                        ),
                    ),
                ),
                diff_path=ws.diff_path,
            ),
        )
        invoked.extend(["edit", "propose"])

    out_path = ws.docs_dir / ".git" / "facts-change.json"
    cmd_export(
        w_ws,
        ExportInput(
            product=PRODUCT_SLUG,
            run_id=ws.run_id,
            out_path=out_path,
            docs_base=ws.docs_base_sha,
            diff_path=ws.diff_path,
        ),
    )
    invoked.append("export")
    return out_path.read_bytes(), raw_writer, invoked


def test_eval_suite_discovery_and_offline_config() -> None:
    suites = discover_suites(["knowledge_writer"])
    ids = [s.id for s in suites]
    assert offline_config.FACTS_RECONCILIATION_SUITE.key in ids
    assert offline_config.FACTS_RECONCILIATION_SUITE.project_id == 2
    assert set(offline_config.FACTS_RECONCILIATION_SUITE.tags) == {"team:docs", "component:knowledge-writer/facts"}
    expected_scorers = {"exit_code_zero", *(s()._name() for s in scorers.FACTS_RECONCILIATION_SCORERS)}
    assert set(offline_config.FACTS_RECONCILIATION_SUITE.scorer_kinds) == expected_scorers
    assert set(offline_config.FACTS_RECONCILIATION_SUITE.scorer_versions) == expected_scorers


def test_prompts_are_authentic_and_never_leak_answers(tmp_path: Path) -> None:
    leaks = ("acme", "sample-product", "TOY-", "43200", "12 hours", "24 * 3600", "claim-unchanged")
    for scenario in TOY_SCENARIOS:
        ws = materialize_case_workspace(scenario, root=tmp_path / scenario.name, run_tag="t1")
        launch_data = server_eval.build_case_launch(ws)
        combined = f"{launch_data.description}\n{launch_data.first_message}"
        for forbidden in leaks:
            assert forbidden not in combined, f"Prompt for {scenario.name} leaked {forbidden!r}"
        if scenario.mode == "facts_and_docs":
            assert "You update the docs in this repository so they match what shipped." in launch_data.description
            assert "FACTS_STAGE=writer" in launch_data.description
            assert "writer-quotes.json" in launch_data.first_message
        else:
            assert "Do NOT edit any files in `DOCS_REPO_DIR`" in launch_data.description
            assert "writer-quotes.json" not in launch_data.first_message


def test_baseline_check_is_noop_and_stage1_triage_matches(tmp_path: Path) -> None:
    base_ws = materialize_case_workspace(SCENARIOS_BY_NAME["pure_addition"], root=tmp_path / "base", run_tag="b0")
    baseline_check_ws = FactsWorkspace(
        facts_dir=base_ws.register_dir / "facts",
        docs_dir=base_ws.docs_dir,
        source_dirs={SOURCE_REPO_KEY: base_ws.source_dir, DOCS_REPO_KEY: base_ws.docs_dir},
        role=CallerRole.JUDGE,
    )
    noop_out = cmd_check(
        baseline_check_ws,
        CheckInput(product=PRODUCT_SLUG, repo=SOURCE_REPO_KEY, commit=base_ws.source_base_sha),
    )
    assert noop_out.action == CheckAction.NOOP

    expected_stage1: dict[str, dict[str, Any]] = {
        "pure_addition": {"unmapped_files": (FRESHNESS_PATH,)},
        "pure_deletion": {"gone_facts": ("EP-API-F-000025",), "contradicted_claims": ("EP-ALL-C-000136",)},
        "single_line_update": {"stale_facts": ("EP-API-F-000023",), "contradicted_claims": ("EP-ALL-C-000290",)},
        "comment_only_recheck": {"recheck_facts": ("EP-API-F-000050",), "contradicted_claims": (), "stale_claims": ()},
        "false_positive_contest": {"stale_facts": ("EP-API-F-000023",), "contradicted_claims": ("EP-ALL-C-000290",)},
        "facts_only_fast_forward": {
            "stale_facts": ("EP-API-F-000439",),
            "stale_claims": ("EP-ALL-C-000012",),
            "unmapped_symbols": (f"{RATE_LIMIT_PATH}#compute_recheck_ttl",),
        },
    }
    for name, checks in expected_stage1.items():
        ws = materialize_case_workspace(SCENARIOS_BY_NAME[name], root=tmp_path / f"s1-{name}", run_tag="s1")
        triaged = ws.stage1_decision.triaged_facts
        for field_name, wanted in checks.items():
            assert getattr(triaged, field_name) == wanted, f"{name}.{field_name} mismatch"


@pytest.mark.parametrize("scenario", TOY_SCENARIOS, ids=[s.name for s in TOY_SCENARIOS])
def test_all_scenarios_solve_verify_settle_and_score_perfectly(
    scenario: FactsReconciliationScenario, tmp_path: Path
) -> None:
    ws = materialize_case_workspace(scenario, root=tmp_path / scenario.name, run_tag="e2e")
    raw_facts, raw_writer, invoked = _solve_scenario_in_process(ws)
    outcome = server_eval.evaluate_exported_artifacts(ws, raw_facts=raw_facts, raw_writer=raw_writer)
    assert outcome.verify_ok, outcome.verify_error
    assert outcome.settle_merged_ok and outcome.settle_closed_ok and outcome.settle_skipped_count == 0

    artifacts = scorers.FactsReconciliationArtifacts(
        exit_code=0,
        scenario=scenario.name,
        mode=scenario.mode,
        run_id=ws.run_id,
        source_diff=ws.source_diff_text,
        baseline_facts=dict(ws.baseline_facts),
        baseline_claims=dict(ws.baseline_claims),
        invoked_facts_tools=invoked,
        **outcome.to_artifact_update(),
    )
    expected = scorers.scenario_expected(scenario)
    for scorer_cls in scorers.FACTS_RECONCILIATION_SCORERS:
        score = scorer_cls()._run_eval_sync(artifacts.model_dump(), expected)
        assert score.score == 1.0, f"{scenario.name} failed {score.name}: {score.metadata}"

    md = report.render_markdown(artifacts.model_dump())
    assert f"# Knowledge Writer facts eval: `{scenario.name}`" in md
    assert "## Settled diffs" in md


def test_scorers_catch_failure_modes() -> None:
    exp = scorers.scenario_expected(SCENARIOS_BY_NAME["false_positive_contest"])
    bad_out: dict[str, Any] = {
        "verify_ok": False,
        "verify_error": "must:claim-unchanged",
        "publication_check_ok": False,
        "settle_merged_ok": True,
        "settle_closed_ok": False,
        "settle_skipped_count": 1,
        "invoked_facts_tools": ["edit", "export"],
        "branch_outcome": "facts_only",
        "docs_files_changed": ["contents/docs/endpoints/caching.mdx"],
        "bindings_count": 1,
        "granted_exceptions": [],
        "settled_facts": {},
        "settled_claims": {},
        "baseline_facts": {},
        "baseline_claims": {},
    }
    for scorer_cls in scorers.FACTS_RECONCILIATION_SCORERS:
        score = scorer_cls()._run_eval_sync(bad_out, exp)
        assert score.score == 0.0, f"{score.name} should have scored 0.0"

    recheck_exp = scorers.scenario_expected(SCENARIOS_BY_NAME["comment_only_recheck"])
    mutated_summary = {
        "settle_merged_ok": True,
        "branch_outcome": "facts_only",
        "docs_files_changed": [],
        "bindings_count": 0,
        "proposed_codes": [],
        "updated_codes": ["EP-API-F-000050"],
        "retired_codes": [],
        "baseline_facts": {"EP-API-F-000050": {"summary": "old"}},
        "settled_facts": {"EP-API-F-000050": {"state": "fresh", "summary": "rewritten"}},
        "baseline_claims": {},
        "settled_claims": {},
    }
    assert scorers.SettledStateAccurate()._run_eval_sync(mutated_summary, recheck_exp).score == 0.0


def test_acp_log_parser_extracts_facts_subcommands_from_claude_and_codex() -> None:
    lines = [
        json.dumps(
            {
                "timestamp": "2026-12-03T10:00:00Z",
                "notification": {
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "c1",
                            "_meta": {"claudeCode": {"toolName": "Bash"}},
                            "rawInput": {
                                "command": "cat facts/data/endpoints.codes.yml && /opt/posthog/scripts/facts query --text x && facts edit EP-API-F-000023"
                            },
                        }
                    },
                },
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-03T10:00:01Z",
                "notification": {
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "c1",
                            "status": "completed",
                            "rawOutput": "ok",
                        }
                    },
                },
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-03T10:00:02Z",
                "notification": {
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "c2",
                            "_meta": {"posthog": {"toolName": "posthog/exec"}},
                            "rawInput": {
                                "cmd": [
                                    "bash",
                                    "-lc",
                                    "facts contest claim-unchanged --target EP-ALL-C-000290 && facts export --out .git/facts-change.json",
                                ]
                            },
                        }
                    },
                },
            }
        ),
    ]
    trace, invoked = report.parse_facts_tool_trace("\n".join(lines))
    assert invoked == ["query", "edit", "contest", "export"]
    assert len(trace) == 2 and trace[0]["facts_subcommands"] == ["query", "edit"]


def test_mounted_case_repos_mounts_only_cloned_repos_restores_env_and_nests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_REPO_MOUNT_MAP", "existing/repo:/tmp/existing")
    ws1 = materialize_case_workspace(SCENARIOS_BY_NAME["pure_addition"], root=tmp_path / "w1", run_tag="m1")
    ws2 = materialize_case_workspace(SCENARIOS_BY_NAME["pure_deletion"], root=tmp_path / "w2", run_tag="m2")
    with runner.mounted_case_repos(ws1, {ws1.source_repo_slug, ws1.docs_repo_slug}):
        assert f"{ws1.docs_repo_slug}:{ws1.docs_dir}" in os.environ["SANDBOX_REPO_MOUNT_MAP"]
        assert ws1.register_repo_slug not in os.environ["SANDBOX_REPO_MOUNT_MAP"]
        with runner.mounted_case_repos(ws2, {ws2.source_repo_slug, ws2.docs_repo_slug, ws2.register_repo_slug}):
            assert f"{ws2.docs_repo_slug}:{ws2.docs_dir}" in os.environ["SANDBOX_REPO_MOUNT_MAP"]
        assert ws2.docs_repo_slug not in os.environ["SANDBOX_REPO_MOUNT_MAP"]
        assert ws1.docs_repo_slug in os.environ["SANDBOX_REPO_MOUNT_MAP"]
    assert os.environ["SANDBOX_REPO_MOUNT_MAP"] == "existing/repo:/tmp/existing"


@pytest.mark.asyncio
async def test_runner_failure_cleans_up_workspace_env_and_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_REPO_MOUNT_MAP", raising=False)
    created_roots: list[Path] = []
    real_materialize = materialize_case_workspace

    def tracking_materialize(scenario: FactsReconciliationScenario) -> MaterializedCaseWorkspace:
        ws = real_materialize(scenario)
        created_roots.append(ws.root)
        return ws

    provider = MagicMock()
    with (
        patch.object(runner, "materialize_case_workspace", side_effect=tracking_materialize),
        patch.object(runner, "_create_writer_run", return_value=_TASK_RUN),
        patch.object(runner, "poll_for_turn", side_effect=RuntimeError("sandbox crashed")),
        patch.object(runner, "_collect_run_outputs", return_value=("", None, None)),
        patch.object(runner, "async_connect", side_effect=RuntimeError("no temporal")),
    ):
        result = await runner.run_facts_reconciliation(
            SCENARIOS_BY_NAME["single_line_update"], _CONTEXT, provider=provider, timeout_seconds=300
        )

    assert result.artifacts.exit_code == 1
    assert isinstance(result.artifacts, scorers.FactsReconciliationArtifacts)
    assert result.artifacts.error_type == "RuntimeError"
    assert not created_roots[0].exists()
    assert "SANDBOX_REPO_MOUNT_MAP" not in os.environ
    provider.register_task.assert_called_once_with(str(_TASK_ID))
    provider.cleanup_case.assert_called_once_with(str(_TASK_ID))


@pytest.mark.asyncio
async def test_cancelled_runner_still_reclaims_sandbox_and_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_REPO_MOUNT_MAP", raising=False)
    started = asyncio.Event()
    created_roots: list[Path] = []
    real_materialize = materialize_case_workspace

    def tracking_materialize(scenario: FactsReconciliationScenario) -> MaterializedCaseWorkspace:
        ws = real_materialize(scenario)
        created_roots.append(ws.root)
        return ws

    async def hang(*_args: object, **_kwargs: object) -> None:
        started.set()
        await asyncio.Event().wait()

    provider = MagicMock()
    with (
        patch.object(runner, "materialize_case_workspace", side_effect=tracking_materialize),
        patch.object(runner, "_create_writer_run", return_value=_TASK_RUN),
        patch.object(runner, "poll_for_turn", side_effect=hang),
        patch.object(runner, "_collect_run_outputs", return_value=("", None, None)),
        patch.object(runner, "async_connect", side_effect=RuntimeError("no temporal")),
    ):
        task = asyncio.create_task(
            runner.run_facts_reconciliation(SCENARIOS_BY_NAME["pure_addition"], _CONTEXT, provider=provider)
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not created_roots[0].exists()
    assert "SANDBOX_REPO_MOUNT_MAP" not in os.environ
    provider.register_task.assert_called_once_with(str(_TASK_ID))
    provider.cleanup_case.assert_called_once_with(str(_TASK_ID))
