"""Sandboxed case runner for Knowledge Writer `facts` reconciliation evals."""

from __future__ import annotations

import os
import time
import asyncio
import difflib
import logging
import threading
import subprocess
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from django.conf import settings

from posthog.integrations import IntegrationManager
from posthog.models import Team
from posthog.temporal.common.client import async_connect

from products.knowledge_writer.backend.logic import facts_guard, launch, writer_change
from products.knowledge_writer.backend.task_profiles import WRITER
from products.posthog_ai.eval_harness.config import SandboxedEvalCase
from products.posthog_ai.eval_harness.harness.providers import SandboxProviderStrategy
from products.posthog_ai.eval_harness.runner import (
    EvalCaseResult,
    SandboxedCaseRunner,
    _finish_workflow,
    _parse_artifacts_from_log,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.agents import CustomPromptSandboxContext, TurnPollTimeout, poll_for_turn
from products.tasks.backend.facade.contracts import AgentTaskRunDTO, TaskRunDTO, TaskRunInputFile
from products.tasks.backend.facade.profiles import GithubAccess, TaskRunOptions
from products.tasks.backend.facade.sandbox import sandbox_repo_path
from products.tasks.backend.logic.services.gateway_model_pin import PRODUCT_ALLOWED_MODELS

from .fixtures import DOCS_ROOTS, FactsReconciliationScenario
from .report import parse_facts_tool_trace
from .scorers import FactsReconciliationArtifacts as FactsReconciliationArtifacts
from .server_eval import PreparedCaseLaunch, build_case_launch, evaluate_exported_artifacts
from .workspace import MaterializedCaseWorkspace, materialize_case_workspace

logger = logging.getLogger(__name__)

CLEANUP_RESERVE_SECONDS = 90
PLACEHOLDER_GITHUB_TOKEN = "eval-fixture-token-not-a-github-credential"
_MOUNT_ENV_KEY = "SANDBOX_REPO_MOUNT_MAP"
_MOUNT_LOCK = threading.Lock()
_ACTIVE_MOUNTS: dict[str, str] = {}
_SAVED_STATE: dict[str, Any] = {}


def _restore_gateway_overrides_locked() -> None:
    if (orig_products := _SAVED_STATE.pop("gateway_products", None)) is not None:
        settings.SANDBOX_AI_GATEWAY_PRODUCTS = orig_products
    if (orig_models := _SAVED_STATE.pop("allowed_models", None)) is not None:
        PRODUCT_ALLOWED_MODELS[WRITER.billing_product] = orig_models


def _enable_gateway_overrides_locked() -> None:
    product = WRITER.billing_product
    if "gateway_products" not in _SAVED_STATE and (orig := getattr(settings, "SANDBOX_AI_GATEWAY_PRODUCTS", None)):
        _SAVED_STATE["gateway_products"] = orig
        products = [p.strip() for p in orig.split(",") if p.strip()]
        settings.SANDBOX_AI_GATEWAY_PRODUCTS = ",".join(dict.fromkeys([*products, product]))
    if "allowed_models" not in _SAVED_STATE and not os.environ.get("LLM_GATEWAY_OPENAI_API_KEY"):
        pin = PRODUCT_ALLOWED_MODELS.get(product)
        claude_only = [m for m in pin or () if m.startswith("claude-")]
        if pin and len(claude_only) < len(pin):
            _SAVED_STATE["allowed_models"] = list(pin)
            PRODUCT_ALLOWED_MODELS[product] = claude_only


def _apply_mount_env_locked() -> None:
    orig_env: str | None = _SAVED_STATE.get("mount_env")
    if not _ACTIVE_MOUNTS:
        if orig_env is None:
            os.environ.pop(_MOUNT_ENV_KEY, None)
        else:
            os.environ[_MOUNT_ENV_KEY] = orig_env
        _restore_gateway_overrides_locked()
        return
    base = [p for p in (orig_env or "").split(",") if p.strip()]
    os.environ[_MOUNT_ENV_KEY] = ",".join([*base, *(f"{k}:{v}" for k, v in sorted(_ACTIVE_MOUNTS.items()))])
    _enable_gateway_overrides_locked()


@contextmanager
def mounted_case_repos(ws: MaterializedCaseWorkspace, cloned_repositories: Collection[str]) -> Iterator[None]:
    """Register per-case local git repos in `SANDBOX_REPO_MOUNT_MAP` and restore on exit."""
    case_repos = {
        ws.source_repo_slug: str(ws.source_dir),
        ws.docs_repo_slug: str(ws.docs_dir),
        ws.register_repo_slug: str(ws.register_dir),
    }
    entries = {slug: path for slug, path in case_repos.items() if slug in cloned_repositories}
    with _MOUNT_LOCK:
        if not _ACTIVE_MOUNTS:
            _SAVED_STATE["mount_env"] = os.environ.get(_MOUNT_ENV_KEY)
        _ACTIVE_MOUNTS.update(entries)
        _apply_mount_env_locked()
    try:
        yield
    finally:
        with _MOUNT_LOCK:
            for slug in entries:
                _ACTIVE_MOUNTS.pop(slug, None)
            _apply_mount_env_locked()
            if not _ACTIVE_MOUNTS:
                _SAVED_STATE.pop("mount_env", None)


def install_eval_github_integration(team_id: int, user_id: int, org_name: str) -> None:
    ext_id = f"kw-eval-{team_id}-{org_name}"
    cfg = {"installation_id": ext_id, "account": {"type": "Organization", "name": org_name}}
    IntegrationManager.github.oauth.create(
        team_id,
        external_id=ext_id,
        config=cfg,
        sensitive_config={"access_token": PLACEHOLDER_GITHUB_TOKEN},
        created_by_id=user_id,
    )


def _store_launch_inputs(
    ws: MaterializedCaseWorkspace, launch_data: PreparedCaseLaunch, team_id: int
) -> list[TaskRunInputFile]:
    stored: list[TaskRunInputFile] = []
    if ws.scenario.mode == "facts_and_docs":
        routed = launch.routed_page_keys_of(launch_data.routing, "/docs/")
        script = launch.change_check_script(ws.docs_base_sha, ws.docs_base_sha, DOCS_ROOTS, "/docs/", routed)
        stored.append(launch.stored_run_input(team_id, launch.CHECK_SCRIPT_ATTACHMENT_NAME, script.encode()))
        stored.extend(launch.stored_source_diffs(team_id, ws.grounding_diff_text))
    stored.append(launch.stored_run_input(team_id, launch.FACTS_DIFF_ATTACHMENT_NAME, ws.source_diff_text.encode()))
    if (spill := launch_data.derived.triaged_facts_spill_bytes) is not None:
        stored.append(launch.stored_run_input(team_id, launch.TRIAGED_FACTS_ATTACHMENT_NAME, spill))
    return stored


CaseLaunchBuilder = Callable[[MaterializedCaseWorkspace], PreparedCaseLaunch]


def _create_writer_run(
    ws: MaterializedCaseWorkspace, context: CustomPromptSandboxContext, launch_data: PreparedCaseLaunch
) -> TaskRunDTO:
    team = Team.objects.get(id=context.team_id)
    install_eval_github_integration(context.team_id, context.user_id, ws.docs_repo_slug.split("/", 1)[0])
    stored_inputs = _store_launch_inputs(ws, launch_data, context.team_id)
    created = tasks_facade.create_and_run_task(
        team=team,
        title=f"KW Eval [{ws.scenario.name}]: {ws.scenario.evidence_title}"[:255],
        description=launch_data.description,
        profile=WRITER,
        user_id=context.user_id,
        repository=ws.docs_repo_slug,
        repositories=list(dict.fromkeys(spec.repository for spec in launch_data.derived.clone_specs)),
        create_pr=False,
        extra_run_state={**launch.no_store_connectors_run_state(), **launch_data.derived.extra_run_state},
        origin_key=launch_data.request.dedupe_id,
        start_workflow=True,
        inactivity_timeout_seconds=launch.WRITER_IDLE_TIMEOUT_SECONDS,
        sandbox_environment_id=context.sandbox_environment_id,
        runtime=context.runtime,
        service_tier=context.service_tier,
        sandbox_resources=context.sandbox_resources,
        sandbox_timeout_seconds=context.sandbox_timeout_seconds,
        options=TaskRunOptions(
            adapter=context.runtime_adapter,
            model=context.model,
            reasoning_effort=context.reasoning_effort,
            github_access=GithubAccess.READ,
            mcp_scopes=[],
            permission_mode=context.initial_permission_mode,
        ),
        before_task_dispatch=launch.attach_run_inputs(
            context.team_id,
            launch_data.description,
            stored_inputs,
            derived_docs_dir=sandbox_repo_path(ws.docs_repo_slug.strip("/")),
            base_internal_env=launch_data.derived.internal_sandbox_env,
        ),
    )
    if created.latest_run is None:
        raise RuntimeError("tasks_facade.create_and_run_task did not return latest_run")
    return created.latest_run


def _read_artifact_or_local(
    run: TaskRunDTO, team_id: int, entry: dict[str, Any] | None, fallback: Path
) -> bytes | None:
    if entry is not None and isinstance(entry.get("storage_path"), str):
        raw, _, _ = tasks_facade.read_task_run_artifact(
            run.id, run.task_id, team_id, storage_path=entry["storage_path"]
        )
        if raw is not None:
            return raw
    return fallback.read_bytes() if fallback.is_file() else None


def _collect_run_outputs(
    ws: MaterializedCaseWorkspace, task_run: TaskRunDTO, team_id: int
) -> tuple[str, bytes | None, bytes | None]:
    run = tasks_facade.get_task_run(task_run.id, team_id=team_id) or task_run
    raw_log = tasks_facade.read_task_run_conversation_logs(run.id, run.task_id, team_id) or ""
    raw_facts = _read_artifact_or_local(
        run,
        team_id,
        facts_guard.facts_change_artifact(run.artifacts),
        ws.docs_dir / ".git" / facts_guard.FACTS_CHANGE_ARTIFACT_NAME,
    )
    raw_writer = _read_artifact_or_local(
        run,
        team_id,
        writer_change.writer_change_artifact(run.artifacts),
        ws.docs_dir / ".git" / writer_change.WRITER_CHANGE_ARTIFACT_NAME,
    )
    return raw_log, raw_facts, raw_writer


async def _finish_run(
    task_run: TaskRunDTO,
    *,
    successful: bool,
    provider: SandboxProviderStrategy,
    on_cleanup: Callable[[], Awaitable[None]] | None,
) -> None:
    if on_cleanup is not None:
        try:
            await on_cleanup()
        except Exception:
            logger.warning("Could not report cleanup progress", exc_info=True)
    try:
        client = await async_connect()
        reason = None if successful else "Knowledge Writer facts reconciliation eval failed"
        await _finish_workflow(
            client.get_workflow_handle(task_run.workflow_id),
            status="completed" if successful else "failed",
            reason=reason,
        )
    except Exception:
        logger.warning("Could not confirm workflow cleanup", exc_info=True)
    finally:
        await asyncio.to_thread(provider.cleanup_case, str(task_run.task_id))


async def _cleanup_and_collect(
    ws: MaterializedCaseWorkspace,
    task_run: TaskRunDTO | None,
    team_id: int,
    *,
    successful: bool,
    provider: SandboxProviderStrategy,
    on_cleanup: Callable[[], Awaitable[None]] | None,
) -> tuple[str, bytes | None, bytes | None]:
    if task_run is None:
        return "", None, None
    outputs: tuple[str, bytes | None, bytes | None] = ("", None, None)
    try:
        outputs = await asyncio.to_thread(_collect_run_outputs, ws, task_run, team_id)
    except Exception:
        logger.warning("Could not read Knowledge Writer run outputs", exc_info=True)
    cleanup_task = asyncio.create_task(
        _finish_run(task_run, successful=successful, provider=provider, on_cleanup=on_cleanup)
    )
    try:
        await asyncio.shield(cleanup_task)
    except asyncio.CancelledError:
        await asyncio.shield(cleanup_task)
        raise
    return outputs


def _initial_artifacts(
    ws: MaterializedCaseWorkspace, context: CustomPromptSandboxContext
) -> FactsReconciliationArtifacts:
    return FactsReconciliationArtifacts(
        exit_code=1,
        scenario=ws.scenario.name,
        mode=ws.scenario.mode,
        run_id=ws.run_id,
        model=context.model,
        runtime_adapter=context.runtime_adapter,
        reasoning_effort=context.reasoning_effort,
        requested_service_tier=context.service_tier,
        source_diff=ws.source_diff_text,
        baseline_facts=dict(ws.baseline_facts),
        baseline_claims=dict(ws.baseline_claims),
    )


async def run_facts_reconciliation(
    scenario: FactsReconciliationScenario,
    context: CustomPromptSandboxContext,
    *,
    provider: SandboxProviderStrategy,
    on_cleanup: Callable[[], Awaitable[None]] | None = None,
    timeout_seconds: float | None = None,
    on_poll_timeout: Callable[[TurnPollTimeout], None] | None = None,
    build_launch: CaseLaunchBuilder = build_case_launch,
    outputs_dir: Path | None = None,
) -> EvalCaseResult:
    ws = await asyncio.to_thread(materialize_case_workspace, scenario)
    artifacts, task_run, raw_log, raw_facts, raw_writer = _initial_artifacts(ws, context), None, "", None, None
    started, deadline = (
        time.monotonic(),
        None if timeout_seconds is None else max(30.0, timeout_seconds - CLEANUP_RESERVE_SECONDS),
    )
    try:
        launch_data = await asyncio.to_thread(build_launch, ws)
        cloned_repositories = {spec.repository for spec in launch_data.derived.clone_specs}
        with mounted_case_repos(ws, cloned_repositories):
            try:
                task_run = await asyncio.to_thread(_create_writer_run, ws, context, launch_data)
                provider.register_task(str(task_run.task_id))
                artifacts.task_id, artifacts.task_run_id = str(task_run.task_id), str(task_run.id)
                dto = AgentTaskRunDTO(
                    task_id=task_run.task_id,
                    run_id=task_run.id,
                    team_id=context.team_id,
                    workflow_id=task_run.workflow_id,
                )
                await poll_for_turn(dto, max_poll_seconds=int(deadline) if deadline is not None else None)
                artifacts.exit_code = 0
            except TurnPollTimeout as err:
                artifacts.error_type, artifacts.stderr = "TurnPollTimeout", str(err)[:2000]
                if on_poll_timeout is not None:
                    on_poll_timeout(err)
            except Exception as err:
                logger.warning("Knowledge Writer facts eval failed", exc_info=True)
                artifacts.error_type, artifacts.stderr = type(err).__name__, str(err)[:2000]
            finally:
                raw_log, raw_facts, raw_writer = await _cleanup_and_collect(
                    ws,
                    task_run,
                    context.team_id,
                    successful=artifacts.exit_code == 0,
                    provider=provider,
                    on_cleanup=on_cleanup,
                )
            outcome = await asyncio.to_thread(
                evaluate_exported_artifacts, ws, raw_facts=raw_facts, raw_writer=raw_writer
            )
            if outputs_dir is not None:
                await asyncio.to_thread(save_run_outputs, ws, outputs_dir, raw_facts=raw_facts, raw_writer=raw_writer)
    finally:
        await asyncio.to_thread(ws.cleanup)

    trace, invoked = parse_facts_tool_trace(raw_log)
    parsed = _parse_artifacts_from_log(raw_log, time.monotonic() - started, agent_finished=artifacts.exit_code == 0)
    merged = artifacts.model_copy(
        update={
            **outcome.to_artifact_update(),
            **{k: v for k, v in parsed.model_dump().items() if k not in {"exit_code", "stderr"}},
            "stderr": artifacts.stderr or parsed.stderr,
            "tool_trace": trace,
            "invoked_facts_tools": invoked,
        }
    )
    return EvalCaseResult(artifacts=merged, raw_log=raw_log, trace_id=artifacts.task_run_id or "")


def save_run_outputs(
    ws: MaterializedCaseWorkspace, outputs_dir: Path, *, raw_facts: bytes | None, raw_writer: bytes | None
) -> None:
    outputs_dir.mkdir(parents=True, exist_ok=True)
    if raw_facts is not None:
        (outputs_dir / facts_guard.FACTS_CHANGE_ARTIFACT_NAME).write_bytes(raw_facts)
    if raw_writer is None:
        return
    (outputs_dir / writer_change.WRITER_CHANGE_ARTIFACT_NAME).write_bytes(raw_writer)
    try:
        change = writer_change.parse_writer_change(raw_writer)
    except writer_change.WriterChangeRefused as refused:
        (outputs_dir / "docs.diff").write_text(f"writer-change.json refused: {refused.reason}\n")
        return
    (outputs_dir / "docs.diff").write_text(_docs_diff(ws.docs_dir, ws.docs_base_sha, change))


def _base_text(docs_dir: Path, docs_base_sha: str, rel: str) -> str:
    shown = subprocess.run(
        ["git", "-C", str(docs_dir), "show", f"{docs_base_sha}:{rel}"], capture_output=True, check=False
    )
    return shown.stdout.decode("utf-8", errors="replace") if shown.returncode == 0 else ""


def _docs_diff(docs_dir: Path, docs_base_sha: str, change: writer_change.WriterChange) -> str:
    hunks: list[str] = []
    for rel in sorted(change.paths):
        before = _base_text(docs_dir, docs_base_sha, rel)
        after = change.written[rel].decode("utf-8", errors="replace") if rel in change.written else ""
        hunks.extend(
            difflib.unified_diff(
                before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{rel}", f"b/{rel}"
            )
        )
    return "".join(hunks)


def facts_case_runner(scenarios: Mapping[str, FactsReconciliationScenario]) -> SandboxedCaseRunner:
    async def run(case: SandboxedEvalCase, context: CustomPromptSandboxContext, **kwargs: Any) -> EvalCaseResult:
        return await run_facts_reconciliation(scenarios[case.name], context, **kwargs)

    return run
