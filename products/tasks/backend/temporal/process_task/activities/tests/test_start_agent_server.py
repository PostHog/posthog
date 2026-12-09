import json
import threading
from dataclasses import replace
from typing import Literal

import pytest
import time_machine
from unittest.mock import MagicMock

from django.db import OperationalError

from posthog.temporal.common.posthog_client import is_expected_activity_failure

from products.tasks.backend.constants import DEV_STACK_IMAGE_NAME
from products.tasks.backend.exceptions import (
    OAuthTokenError,
    OrganizationExecutionError,
    ProcessTaskFatalError,
    SandboxExecutionError,
    SandboxMissingRepositoryError,
    SandboxRateLimitedError,
    SandboxTimeoutError,
)
from products.tasks.backend.facade.contracts import AgentStartupFailure
from products.tasks.backend.facade.profiles import get_task_profile
from products.tasks.backend.logic.services.docker_sandbox import DockerSandbox
from products.tasks.backend.logic.services.launch_preparation_metrics import record_launch_preparation_ms
from products.tasks.backend.logic.services.modal_sandbox import ModalSandbox
from products.tasks.backend.logic.services.sandbox import ExecutionResult, SandboxConfig, sandbox_repo_path
from products.tasks.backend.logic.services.startup_failure import AgentServerStartupError
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import TaskProcessingContext
from products.tasks.backend.temporal.process_task.activities.start_agent_server import (
    CollectAgentShadowResultInput,
    StartAgentServerInput,
    _agentsh_domains_for,
    _emit_agent_server_log_tail,
    _ensure_repository_on_disk,
    _invoke_start_agent_server,
    _launch_agent_shadow,
    _launch_run_policy,
    _LaunchParams,
    _network_enforcement_observation,
    _prepare_launch,
    _read_agent_shadow_result,
    _record_boot_total,
    _resolve_protected_base_branch,
    _restore_native_git_stat_checks,
    _spawn_post_ready_diagnostics,
    await_agent_server_ready,
    collect_agent_shadow_result,
    launch_agent_server,
    start_agent_server,
)
from products.tasks.backend.temporal.process_task.ai_gateway_token import resolve_sandbox_ai_product
from products.tasks.backend.temporal.process_task.utils import UserMcpServerConfigs


@pytest.fixture(autouse=True)
def organization_state(mocker):
    teams = mocker.patch("products.tasks.backend.temporal.process_task.organization.Team.objects.filter")
    state = teams.return_value.values_list.return_value.first
    state.return_value = (False, True)
    return state


@pytest.fixture(autouse=True)
def bundled_skills(mocker):
    return mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.posthog_code_keeps_bundled_skills",
        return_value=False,
    )


@pytest.fixture(autouse=True)
def task_run_state(mocker):
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.transaction.atomic")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.update_state_atomic"
    )
    runs = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.objects.filter"
    )
    state = runs.return_value.values_list.return_value.first
    state.return_value = None
    startup = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.objects.select_for_update"
    )
    startup.return_value.only.return_value.get.return_value = mocker.Mock(state={}, is_terminal=False)
    return state


@time_machine.travel("2026-08-06T12:01:30Z", tick=False)
def test_record_boot_total_excludes_wizard_time_and_labels_runtime(mocker) -> None:
    record_metric = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.record_boot_total_ms"
    )
    input = StartAgentServerInput(
        context=_context(),
        sandbox_id="sandbox-id",
        sandbox_url="https://sandbox.example",
        workflow_start_at="2026-08-06T12:00:00+00:00",
        boot_excluded_ms=60_000,
    )

    assert _record_boot_total(input) == 30_000
    record_metric.assert_called_once_with(
        30_000,
        boot_path="classic",
        used_snapshot=None,
        has_repo=False,
        origin_product=None,
        runtime="gvisor",
    )


def _context(
    *,
    sandbox_event_ingest_enabled: bool = False,
    github_integration_id: int | None = None,
    repository: str | None = None,
    branch: str | None = None,
    state: dict | None = None,
    allowed_domains: list[str] | None = None,
    agentsh_domain_allowlist: list[str] | None = None,
    network_policy_fingerprint: str | None = None,
    use_modal_vm_sandbox: bool = False,
    use_modal_network_allowlist: bool = False,
    claude_model_access: Literal["posthog-gateway", "own-subscription"] = "posthog-gateway",
    codex_model_access: Literal["posthog-gateway", "own-subscription"] = "posthog-gateway",
    agent_shadow_enabled: bool = False,
) -> TaskProcessingContext:
    return TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=github_integration_id,
        repository=repository,
        distinct_id="distinct-id",
        state=state,
        sandbox_event_ingest_enabled=sandbox_event_ingest_enabled,
        allowed_domains=allowed_domains,
        agentsh_domain_allowlist=agentsh_domain_allowlist,
        network_policy_fingerprint=network_policy_fingerprint,
        use_modal_vm_sandbox=use_modal_vm_sandbox,
        use_modal_network_allowlist=use_modal_network_allowlist,
        claude_model_access=claude_model_access,
        codex_model_access=codex_model_access,
        agent_shadow_enabled=agent_shadow_enabled,
        _branch=branch,
    )


@pytest.mark.parametrize(
    "context,expected_observation,expected_agentsh_domains",
    [
        (_context(), "unrestricted", None),
        (
            _context(allowed_domains=["example.com"], agentsh_domain_allowlist=["example.com"]),
            "agentsh_ready",
            ["example.com"],
        ),
        (
            _context(
                allowed_domains=["example.com"],
                agentsh_domain_allowlist=["example.com", "api.posthog.com"],
            ),
            "agentsh_ready",
            ["example.com", "api.posthog.com"],
        ),
        (
            _context(
                allowed_domains=["example.com"],
                agentsh_domain_allowlist=["example.com", "api.posthog.com"],
                use_modal_network_allowlist=True,
            ),
            "modal_requested_sandbox_created_agentsh_ready",
            ["example.com", "api.posthog.com"],
        ),
        (
            _context(
                allowed_domains=["example.com"],
                agentsh_domain_allowlist=["example.com", "api.posthog.com"],
                use_modal_vm_sandbox=True,
                use_modal_network_allowlist=True,
                network_policy_fingerprint="policy-hash",
            ),
            "modal_requested_sandbox_created_agentsh_ready",
            ["example.com", "api.posthog.com"],
        ),
    ],
)
def test_network_enforcement_observation_matches_completed_checks(
    context: TaskProcessingContext,
    expected_observation: str,
    expected_agentsh_domains: list[str] | None,
) -> None:
    assert _network_enforcement_observation(context) == expected_observation
    assert _agentsh_domains_for(context) == expected_agentsh_domains


@pytest.mark.parametrize("shared_infrastructure", [True, False])
def test_uncompiled_context_adds_the_runs_chosen_infrastructure(mocker, shared_infrastructure: bool) -> None:
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.enforced_egress_domains",
        side_effect=lambda *, shared_infrastructure: ["*.posthog.com"] if shared_infrastructure else ["run.example"],
    )
    context = _context(allowed_domains=["example.com"])
    context.shared_infrastructure_egress = shared_infrastructure

    expected = ["example.com", "*.posthog.com" if shared_infrastructure else "run.example"]
    assert _agentsh_domains_for(context) == expected


@pytest.mark.parametrize("activity_fn", [start_agent_server, launch_agent_server, await_agent_server_ready])
async def test_pending_deletion_blocks_agent_start(mocker, organization_state, activity_fn) -> None:
    organization_state.return_value = (True, True)
    sandbox_class = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id"
    )

    with pytest.raises(OrganizationExecutionError) as error:
        await activity_fn(
            StartAgentServerInput(context=_context(), sandbox_id="sandbox-id", sandbox_url="https://sandbox.example")
        )

    assert error.value.non_retryable is True
    assert error.value.context["reason"] == "organization_pending_deletion"
    sandbox_class.return_value.get_by_id.assert_not_called()


@pytest.mark.parametrize("pending_deletion", [False, True])
async def test_start_failure_does_not_report_network_enforcement_observation(
    mocker, organization_state, pending_deletion: bool
) -> None:
    organization_state.side_effect = [(False, True), (pending_deletion, True)]
    context = _context(
        allowed_domains=["example.com"],
        agentsh_domain_allowlist=["example.com", "api.posthog.com"],
        use_modal_vm_sandbox=True,
        use_modal_network_allowlist=True,
        network_policy_fingerprint="policy-hash",
    )
    sandbox = mocker.Mock()
    sandbox.supports_combined_agent_server_start_and_health.return_value = False
    sandbox.wait_for_agent_server_ready.side_effect = RuntimeError("health check failed")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._prepare_launch",
        return_value=mocker.Mock(),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._invoke_start_agent_server",
        side_effect=lambda *args, **kwargs: record_launch_preparation_ms(1250, "COMPLETED"),
    )
    preparation_meter = mocker.patch("products.tasks.backend.logic.services.launch_preparation_metrics.metric_meter")
    record_observation = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._record_network_enforcement_observation"
    )

    with pytest.raises(OrganizationExecutionError if pending_deletion else RuntimeError) as error:
        await start_agent_server(
            StartAgentServerInput(
                context=context,
                sandbox_id="sandbox-id",
                sandbox_url="https://sandbox.example",
            )
        )

    if pending_deletion:
        assert isinstance(error.value, OrganizationExecutionError)
        assert error.value.non_retryable is True
        assert error.value.context["reason"] == "organization_pending_deletion"
    else:
        assert str(error.value) == "health check failed"
    record_observation.assert_not_called()
    sandbox.wait_for_agent_server_ready.assert_called_once()
    preparation_meter.return_value.with_additional_attributes.assert_called_once_with(
        {
            "boot_path": "classic",
            "runtime": "vm",
            "origin_product": "unknown",
            "used_snapshot": "unknown",
            "status": "COMPLETED",
        }
    )


@pytest.mark.parametrize("use_vm", [False, True])
async def test_deferred_launch_labels_preparation_metric(mocker, use_vm: bool) -> None:
    prefix = "products.tasks.backend.temporal.process_task.activities.start_agent_server"
    mocker.patch(f"{prefix}.get_sandbox_class_for_sandbox_id")
    mocker.patch(f"{prefix}._prepare_launch")
    mocker.patch(f"{prefix}._launch_agent_shadow", return_value=False)
    mocker.patch(f"{prefix}._record_agent_server_launch")
    mocker.patch(
        f"{prefix}._invoke_start_agent_server",
        side_effect=lambda *args, **kwargs: record_launch_preparation_ms(1250, "COMPLETED"),
    )
    preparation_meter = mocker.patch("products.tasks.backend.logic.services.launch_preparation_metrics.metric_meter")

    await launch_agent_server(
        StartAgentServerInput(
            context=_context(use_modal_vm_sandbox=use_vm),
            sandbox_id="sandbox-id",
            sandbox_url="https://sandbox.example",
            boot_path="overlap",
            used_snapshot=False,
        )
    )

    preparation_meter.return_value.with_additional_attributes.assert_called_once_with(
        {
            "boot_path": "overlap",
            "runtime": "vm" if use_vm else "gvisor",
            "origin_product": "unknown",
            "used_snapshot": "false",
            "status": "COMPLETED",
        }
    )


@pytest.mark.parametrize("error_type", [SandboxExecutionError, SandboxTimeoutError])
def test_invoke_start_agent_server_preserves_process_task_error(mocker, error_type) -> None:
    context = _context()
    error = error_type(
        "Agent-server failed to start",
        {"sandbox_id": "sandbox-id", "failure_reason": "not ready"},
        cause=RuntimeError("not ready"),
        capture=False,
    )
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.start_agent_server.side_effect = error
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._emit_agent_server_log_tail"
    )

    with pytest.raises(error_type) as raised:
        _invoke_start_agent_server(sandbox, context, mocker.Mock(agentsh_domains=None), repo_ready_file=None)

    assert raised.value is error


def test_invoke_start_agent_server_skips_log_tails_when_rate_limited(mocker) -> None:
    error = SandboxRateLimitedError("Sandbox control plane is rate limited", {"sandbox_id": "sandbox-id"})
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.start_agent_server.side_effect = error
    emit_agentsh = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._emit_agentsh_log_tail"
    )
    emit_agent_server = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._emit_agent_server_log_tail"
    )

    with pytest.raises(SandboxRateLimitedError) as raised:
        _invoke_start_agent_server(
            sandbox, _context(), mocker.Mock(agentsh_domains=["example.com"]), repo_ready_file=None
        )

    assert raised.value is error
    emit_agentsh.assert_not_called()
    emit_agent_server.assert_not_called()


@pytest.mark.parametrize(
    "is_modal, use_modal_vm_sandbox, expected_runtime",
    [(True, True, "vm"), (True, False, "gvisor"), (False, True, None)],
    ids=["modal_vm", "modal_gvisor", "non_modal"],
)
def test_invoke_start_agent_server_forwards_sandbox_runtime(
    mocker, is_modal: bool, use_modal_vm_sandbox: bool, expected_runtime: str | None
) -> None:
    sandbox = mocker.Mock(spec=ModalSandbox, id="sandbox-id") if is_modal else mocker.Mock(id="sandbox-id")
    sandbox.start_agent_server.return_value = None

    _invoke_start_agent_server(
        sandbox,
        _context(use_modal_vm_sandbox=use_modal_vm_sandbox),
        mocker.Mock(agentsh_domains=None),
        repo_ready_file=None,
    )

    assert sandbox.start_agent_server.call_args.kwargs["sandbox_runtime"] == expected_runtime


def test_invoke_start_agent_server_launches_the_agent_with_the_run_policy(mocker) -> None:
    sandbox = DockerSandbox(container_id="c" * 64, config=SandboxConfig(name="test-sandbox"), host_port=8000)
    commands: list[str] = []

    def execute(command: str, **kwargs) -> ExecutionResult:
        commands.append(command)
        return ExecutionResult(stdout="", stderr="", exit_code=0)

    mocker.patch.object(sandbox, "is_running", return_value=True)
    mocker.patch.object(sandbox, "write_file", return_value=ExecutionResult(stdout="", stderr="", exit_code=0))
    mocker.patch.object(sandbox, "execute", side_effect=execute)
    params = _LaunchParams(
        mcp_configs=[],
        relayed_mcp_servers=[],
        actor_user_id=None,
        agentsh_domains=None,
        protected_base_branch=None,
        event_ingest_token=None,
        task_run_session_token=None,
        codex_run_token=None,
        event_ingest_url=None,
        run_policy='{"finish_tool":true}',
    )

    _invoke_start_agent_server(sandbox, _context(), params, repo_ready_file=None)

    assert any("""POSTHOG_TASK_RUN_POLICY='{"finish_tool":true}'""" in command for command in commands)


@pytest.mark.parametrize(
    ("error", "expected_statuses"),
    [
        (
            SandboxExecutionError(
                "Agent-server failed to start",
                {"health_poll_ms": 120, "start_and_health_ms": 150},
                cause=RuntimeError("not ready"),
                capture=False,
            ),
            ["COMPLETED", "FAILED"],
        ),
        (
            SandboxTimeoutError(
                "Execution timed out",
                {"timeout_seconds": 155},
                cause=RuntimeError("timed out"),
                capture=False,
            ),
            ["FAILED"],
        ),
    ],
)
async def test_combined_start_failure_records_step_statuses(mocker, error, expected_statuses) -> None:
    context = _context()
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.supports_combined_agent_server_start_and_health.return_value = True
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._prepare_launch",
        return_value=mocker.Mock(agentsh_domains=None),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._invoke_start_agent_server",
        side_effect=error,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._launch_agent_shadow",
        return_value=False,
    )
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")
    record_step = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.record_agent_server_step_ms"
    )

    with pytest.raises(type(error)) as raised:
        await start_agent_server(
            StartAgentServerInput(
                context=context,
                sandbox_id="sandbox-id",
                sandbox_url="https://sandbox.example",
                used_snapshot=True,
            )
        )

    assert raised.value is error
    assert [record.kwargs["status"] for record in record_step.call_args_list] == expected_statuses
    assert all(record.kwargs["used_snapshot"] is True for record in record_step.call_args_list)
    if len(record_step.call_args_list) == 2:
        assert record_step.call_args_list[0].args[:2] == ("agent_server_invoke", 30)
        assert record_step.call_args_list[1].args[:2] == ("agent_server_health", 120)


@pytest.mark.parametrize(
    ("activity", "boot_path"),
    [(start_agent_server, "classic"), (await_agent_server_ready, "overlap")],
)
async def test_agent_server_boot_phases_are_recorded_as_step_metrics(mocker, activity, boot_path) -> None:
    context = _context()
    context.origin_product = "review_hog"
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.supports_combined_agent_server_start_and_health.return_value = False
    sandbox.read_agent_server_boot_metrics.return_value = (
        90,
        {"context_fetch": 40, "repository_ready": 1200, "server_total": 1400},
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.current_activity_attempt",
        return_value=1,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._prepare_launch",
        return_value=mocker.Mock(agentsh_domains=None),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._invoke_start_agent_server"
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._record_agent_server_launch"
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._record_network_enforcement_observation"
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._spawn_post_ready_diagnostics"
    )
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server._launch_agent_shadow")
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.update_state_atomic"
    )
    record_step = mocker.patch("products.tasks.backend.temporal.metrics.record_agent_server_step_ms")
    metric_meter = mocker.patch("products.tasks.backend.temporal.metrics._metric_meter")

    await activity(
        StartAgentServerInput(
            context=context,
            sandbox_id="sandbox-id",
            sandbox_url="https://sandbox.example",
            boot_path=boot_path,
            used_snapshot=True,
        )
    )

    read_labels = next(
        call.args[0] for call in metric_meter.call_args_list if call.args[0]["step"] == "read_agent_boot_metrics"
    )
    assert read_labels["origin_product"] == "review_hog"
    assert read_labels["runtime"] == "gvisor"
    assert read_labels["boot_path"] == boot_path
    assert read_labels["used_snapshot"] == "true"

    assert [record.args for record in record_step.call_args_list] == [
        ("agent_server_phase_context_fetch", 40, boot_path),
        ("agent_server_phase_repository_ready", 1200, boot_path),
        ("agent_server_phase_server_total", 1400, boot_path),
    ]
    assert all(
        record.kwargs == {"used_snapshot": True, "origin_product": "review_hog", "runtime": "gvisor"}
        for record in record_step.call_args_list
    )


@pytest.mark.parametrize(("attempt", "expects_relaunch"), [(1, False), (2, True), (3, True)])
async def test_await_agent_server_ready_relaunches_on_activity_retries(mocker, attempt, expects_relaunch) -> None:
    context = _context()
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.start_agent_server.side_effect = lambda **kwargs: record_launch_preparation_ms(1250, "COMPLETED")
    preparation_meter = mocker.patch("products.tasks.backend.logic.services.launch_preparation_metrics.metric_meter")
    sandbox.execute.return_value.stdout = ""
    sandbox.read_agent_server_boot_metrics.return_value = (None, {})
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.current_activity_attempt",
        return_value=attempt,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._prepare_launch",
        return_value=_LaunchParams(
            mcp_configs=[],
            relayed_mcp_servers=[],
            actor_user_id=None,
            agentsh_domains=None,
            protected_base_branch=None,
            event_ingest_token=None,
            task_run_session_token=None,
            codex_run_token=None,
            event_ingest_url=None,
            run_policy="{}",
        ),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.update_state_atomic"
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._record_network_enforcement_observation"
    )
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._spawn_post_ready_diagnostics"
    )
    record_retry = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.increment_agent_server_readiness_retry"
    )

    result = await await_agent_server_ready(
        StartAgentServerInput(
            context=context,
            sandbox_id="sandbox-id",
            sandbox_url="https://sandbox.example",
            boot_path="overlap",
        )
    )

    assert result.sandbox_url == "https://sandbox.example"
    sandbox.wait_for_agent_server_ready.assert_called_once_with(None, claude_model_access="posthog-gateway")
    if expects_relaunch:
        preparation_meter.return_value.with_additional_attributes.assert_called_once_with(
            {
                "boot_path": "overlap",
                "runtime": "gvisor",
                "origin_product": "unknown",
                "used_snapshot": "unknown",
                "status": "COMPLETED",
            }
        )
        sandbox.start_agent_server.assert_called_once()
        assert sandbox.start_agent_server.call_args.kwargs["wait_for_health"] is False
        record_retry.assert_called_once_with(
            attempt,
            "succeeded",
            boot_path="overlap",
            origin_product=None,
            runtime="gvisor",
        )
    else:
        sandbox.start_agent_server.assert_not_called()
        preparation_meter.assert_not_called()
        record_retry.assert_not_called()


@pytest.mark.parametrize("boot_path", ["classic", "combined", "overlap"])
@pytest.mark.parametrize(
    "retryability",
    [
        "requires_action",
        "image_requires_action",
        "transient",
        "unknown",
        "other_run",
        "claude_credential",
        "codex_credential",
        "gateway_credential",
        None,
    ],
)
async def test_startup_failure_controls_readiness_retries(mocker, task_run_state, boot_path, retryability) -> None:
    credential = retryability in {"claude_credential", "codex_credential", "gateway_credential"}
    context = _context(
        state={"runtime_adapter": "codex"} if retryability == "codex_credential" else None,
        claude_model_access="own-subscription" if retryability == "claude_credential" else "posthog-gateway",
        codex_model_access="own-subscription" if retryability == "codex_credential" else "posthog-gateway",
    )
    requires_action = retryability in {"requires_action", "image_requires_action"} or credential
    reported = retryability in {"image_requires_action", "gateway_credential", "codex_credential"}
    task_run_state.return_value = {
        "startup_failure": {
            "provider": "claude",
            "phase": "sdk_initialization",
            "reason": "proxy_invalid",
            "retryability": "requires_action",
        }
    }
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.supports_combined_agent_server_start_and_health.return_value = boot_path == "combined"
    failure = (
        AgentServerStartupError(
            AgentStartupFailure(
                provider="codex" if retryability == "codex_credential" else "claude",
                phase="sdk_initialization",
                reason="credential_unavailable"
                if credential
                else "sandbox_required_unavailable"
                if retryability == "requires_action"
                else "proxy_invalid",
                retryability="requires_action"
                if retryability in {"other_run", "image_requires_action"} or credential
                else retryability,
            ),
            "another-run" if retryability == "other_run" else context.run_id,
            sandbox.id,
        )
        if retryability is not None
        else SandboxExecutionError(
            "Agent startup failed", {"run_id": context.run_id}, RuntimeError("startup"), capture=False
        )
    )
    sandbox.wait_for_agent_server_ready.side_effect = failure
    prefix = "products.tasks.backend.temporal.process_task.activities.start_agent_server."
    mocker.patch(prefix + "get_sandbox_class_for_sandbox_id", **{"return_value.get_by_id.return_value": sandbox})
    mocker.patch(prefix + "current_activity_attempt", return_value=1)
    mocker.patch(prefix + "_prepare_launch", return_value=mocker.Mock(agentsh_domains=None))
    mocker.patch(prefix + "_launch_agent_shadow")
    mocker.patch(prefix + "_emit_agent_server_log_tail")
    mocker.patch(prefix + "_invoke_start_agent_server", side_effect=failure if boot_path == "combined" else None)
    activity_fn = await_agent_server_ready if boot_path == "overlap" else start_agent_server

    with pytest.raises(ProcessTaskFatalError if requires_action else SandboxExecutionError) as error:
        await activity_fn(
            StartAgentServerInput(
                context=context,
                sandbox_id=sandbox.id,
                sandbox_url="https://sandbox.example",
                boot_path=boot_path,
            )
        )

    assert error.value.non_retryable is requires_action
    assert is_expected_activity_failure(error.value) is (requires_action and not reported)
    if credential:
        assert "Settings > Harness" in str(error.value)
        assert ("credential_request" in str(error.value)) is (retryability != "codex_credential")
    elif retryability == "requires_action":
        assert "Remove the sandbox requirement from the repository settings" in str(error.value)
    elif requires_action:
        assert "Check the sandbox proxy URL, then retry." in str(error.value)
    if requires_action:
        assert error.value.type == "ProcessTaskFatalError"
    else:
        assert error.value is failure


@pytest.mark.parametrize("pending_deletion", [False, True])
async def test_await_agent_server_ready_records_failed_relaunch(
    mocker, organization_state, pending_deletion: bool
) -> None:
    organization_state.side_effect = [(False, True), (pending_deletion, True)]
    context = _context()
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.start_agent_server.side_effect = RuntimeError("session did not initialize")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.current_activity_attempt",
        return_value=2,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._prepare_launch",
        return_value=_LaunchParams(
            mcp_configs=[],
            relayed_mcp_servers=[],
            actor_user_id=None,
            agentsh_domains=None,
            protected_base_branch=None,
            event_ingest_token=None,
            task_run_session_token=None,
            codex_run_token=None,
            event_ingest_url=None,
            run_policy="{}",
        ),
    )
    mocker.patch("products.tasks.backend.exceptions.capture_exception")
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._emit_agent_server_log_tail"
    )
    record_retry = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.increment_agent_server_readiness_retry"
    )

    with pytest.raises(OrganizationExecutionError if pending_deletion else SandboxExecutionError) as error:
        await await_agent_server_ready(
            StartAgentServerInput(
                context=context,
                sandbox_id="sandbox-id",
                sandbox_url="https://sandbox.example",
                boot_path="overlap",
            )
        )

    assert error.value.non_retryable is pending_deletion
    if pending_deletion:
        assert error.value.context["reason"] == "organization_pending_deletion"

    record_retry.assert_called_once_with(
        2,
        "failed",
        boot_path="overlap",
        origin_product=None,
        runtime="gvisor",
    )


def _mock_github_integration(mocker, pr_base: str | None):
    integration = mocker.Mock()
    integration.access_token_expired.return_value = False
    integration.get_open_pr_base_for_head.return_value = pr_base
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.IntegrationManager.github.oauth.get",
        return_value=mocker.Mock(),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.GitHubIntegration",
        return_value=integration,
    )
    return integration


def test_prepare_launch_retries_task_read_and_keeps_db_drop_identity(mocker) -> None:
    task_get = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.Task.objects.select_related"
    ).return_value.get
    task_get.side_effect = [
        OperationalError("server conn crashed?"),
        OperationalError("server conn crashed?"),
    ]

    with pytest.raises(OperationalError):
        _prepare_launch(_context(), mocker.Mock(), "sandbox-id", mocker.Mock())

    assert task_get.call_count == 2


@pytest.mark.parametrize(
    "raised,expected",
    [
        (OperationalError("server conn crashed?"), OperationalError),
        (RuntimeError("token mint failed"), OAuthTokenError),
    ],
)
def test_prepare_launch_relabels_only_non_transient_token_errors(mocker, raised, expected) -> None:
    task = mocker.Mock(internal=True, stored_profile=None, created_by_id=None, team_id=1)
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.Task.objects.select_related"
    ).return_value.get.return_value = task
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_task_run_credential_user",
        return_value=None,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.create_oauth_access_token_for_run",
        side_effect=raised,
    )

    with pytest.raises(expected):
        _prepare_launch(_context(), mocker.Mock(), "sandbox-id", mocker.Mock())


@pytest.mark.parametrize(
    "pr_base,branch,expected",
    [
        # Quick action started on an existing PR head: protect the PR's base, not the head.
        ("master", "posthog-code/ci-test-break", "master"),
        # New task started off a base branch: keep protecting it (the agent branches off it).
        (None, "release/direct-upload", "release/direct-upload"),
        # No working branch: nothing to protect.
        (None, None, None),
    ],
)
def test_resolve_protected_base_branch(mocker, pr_base, branch, expected) -> None:
    _mock_github_integration(mocker, pr_base=pr_base)
    context = _context(github_integration_id=42, repository="PostHog/posthog", branch=branch)
    assert _resolve_protected_base_branch(context) == expected


@pytest.mark.parametrize(
    "stack_base_branch,expected",
    [
        # A stacked run starts on the lower layer's head: protect that head as the PR base.
        ("posthog-self-driving/layer-one-abc123", "posthog-self-driving/layer-one-abc123"),
        # The marker names another branch, so the run moved on and the open PR lookup decides.
        ("posthog-self-driving/other-def456", "master"),
    ],
)
def test_resolve_protected_base_branch_for_stacked_run(mocker, stack_base_branch, expected) -> None:
    _mock_github_integration(mocker, pr_base="master")
    context = _context(
        github_integration_id=42,
        repository="PostHog/posthog",
        branch="posthog-self-driving/layer-one-abc123",
        state={"stack_base_branch": stack_base_branch},
    )
    assert _resolve_protected_base_branch(context) == expected


def test_resolve_protected_base_skips_lookup_without_repository(mocker) -> None:
    get = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.IntegrationManager.github.oauth.get",
    )
    context = _context(github_integration_id=42, repository=None, branch="some-branch")
    assert _resolve_protected_base_branch(context) is None
    get.assert_not_called()


def _mock_prepare_launch_dependencies(mocker) -> None:
    prefix = "products.tasks.backend.temporal.process_task.activities.start_agent_server"
    task = mocker.Mock(
        internal=True,
        stored_profile=None,
        runtime="claude",
        origin_product=None,
        mcp_builtin_agent_key=None,
        mcp_credential_owner_id=None,
        mcp_gateway_server_allowlist=None,
    )
    mocker.patch(f"{prefix}.Task.objects.select_related").return_value.get.return_value = task
    mocker.patch(f"{prefix}.get_task_run_credential_user", return_value=None)
    mocker.patch(f"{prefix}.create_oauth_access_token_for_run", return_value="access-token")
    mocker.patch(f"{prefix}.TaskRun.objects.filter").return_value.first.return_value = mocker.Mock()
    mocker.patch(f"{prefix}.get_sandbox_ph_mcp_configs", return_value=[])
    mocker.patch(f"{prefix}.get_user_mcp_server_configs", return_value=UserMcpServerConfigs(configs=[]))
    mocker.patch(f"{prefix}.get_imported_mcp_server_configs", return_value=[])
    mocker.patch(f"{prefix}.get_relayed_mcp_server_names", return_value=[])
    mocker.patch(f"{prefix}.emit_agent_log")
    mocker.patch(f"{prefix}.release_task_run_milestone_claims")


def test_prepare_launch_releases_boot_milestone_claims(mocker) -> None:
    prefix = "products.tasks.backend.temporal.process_task.activities.start_agent_server"
    _mock_prepare_launch_dependencies(mocker)
    mocker.patch(f"{prefix}.TaskRun.objects.filter").return_value.first.return_value = mocker.Mock(
        state={"use_dedicated_stream": True}
    )
    release = mocker.patch(f"{prefix}.release_task_run_milestone_claims")

    _prepare_launch(_context(), "read_only", "sandbox-id", mocker.Mock())

    release.assert_called_once_with("run-id", True)


@pytest.mark.parametrize(
    "origin_product,run_state,expected",
    [
        ("workflow", {"end_run_when_done": True}, (True, True, "workflows")),
        ("signal_report", {}, (True, False, "signals")),
        ("signal_report", {"billing_product": "posthog_ai"}, (True, False, "posthog_ai")),
    ],
    ids=["end_run_opt_in", "origin_billing_product", "run_billing_override"],
)
def test_prepare_launch_resolves_the_run_policy_from_the_task_and_its_run(
    mocker, origin_product: str, run_state: dict, expected: tuple[bool, bool, str]
) -> None:
    prefix = "products.tasks.backend.temporal.process_task.activities.start_agent_server"
    _mock_prepare_launch_dependencies(mocker)
    mocker.patch(f"{prefix}.Task.objects.select_related").return_value.get.return_value = mocker.Mock(
        internal=False,
        stored_profile=None,
        runtime="claude",
        origin_product=origin_product,
        signal_report_source_id=None,
        mcp_builtin_agent_key=None,
        mcp_credential_owner_id=None,
        mcp_gateway_server_allowlist=None,
    )
    mocker.patch(f"{prefix}.TaskRun.objects.filter").return_value.first.return_value = mocker.Mock(state=run_state)

    params = _prepare_launch(_context(), "read_only", "sandbox-id", mocker.Mock())

    policy = json.loads(params.run_policy)
    assert (policy["finish_tool"], policy["finish_report_required"], policy["billing_product"]) == expected
    assert policy["run_id"] == "run-id"


def test_launch_run_policy_carries_the_product_the_agent_splits_by_stage(mocker) -> None:
    profile = get_task_profile("signals.research")
    task = mocker.Mock(internal=not profile.listed, stored_profile=profile, origin_product=profile.origin_product)

    sent = json.loads(_launch_run_policy(task, "run-id", {"ai_stage": "research"}))["billing_product"]

    pinned = resolve_sandbox_ai_product(
        task.origin_product, "research", internal=task.internal, profile_billing_product=profile.billing_product
    )
    split_by_the_agent = resolve_sandbox_ai_product(
        task.origin_product, "research", internal=task.internal, profile_billing_product=sent
    )
    assert (sent, split_by_the_agent) == ("signals", pinned)


def test_launch_run_policy_carries_the_profile_tool_only_restriction(mocker) -> None:
    profile = get_task_profile("signals.research")
    profile = replace(profile, agent_policy=replace(profile.agent_policy, tool_only=True))
    task = mocker.Mock(internal=not profile.listed, stored_profile=profile, origin_product=profile.origin_product)

    assert json.loads(_launch_run_policy(task, "run-id", {}))["tool_only"] is True


@pytest.mark.parametrize(
    "pr_base,lookup_error,lookup_hangs,expected",
    [
        ("master", None, False, "master"),
        (None, None, False, "posthog-code/fix"),
        (None, RuntimeError("boom"), False, "posthog-code/fix"),
        ("master", None, True, "posthog-code/fix"),
    ],
)
def test_prepare_launch_resolves_protected_base_branch_alongside_preparation(
    mocker, pr_base, lookup_error, lookup_hangs, expected
) -> None:
    prefix = "products.tasks.backend.temporal.process_task.activities.start_agent_server"
    _mock_prepare_launch_dependencies(mocker)
    if lookup_error is not None:
        mocker.patch(f"{prefix}.IntegrationManager.github.oauth.get", side_effect=lookup_error)
    else:
        integration = _mock_github_integration(mocker, pr_base=pr_base)
    if lookup_hangs:
        release = threading.Event()
        integration.get_open_pr_base_for_head.side_effect = lambda *_: release.wait(5) and pr_base
        mocker.patch(f"{prefix}.PROTECTED_BASE_BRANCH_JOIN_TIMEOUT_SECONDS", 0.01)
        threading.Timer(1.0, release.set).start()
    context = _context(github_integration_id=42, repository="PostHog/posthog", branch="posthog-code/fix")

    params = _prepare_launch(context, "read_only", "sandbox-id", mocker.Mock())
    for thread in threading.enumerate():
        if thread.name.startswith("protected-base-branch-"):
            thread.join(5)

    assert params.protected_base_branch == expected


def test_resolve_protected_base_falls_back_to_branch_on_error(mocker) -> None:
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.IntegrationManager.github.oauth.get",
        side_effect=RuntimeError("boom"),
    )
    context = _context(github_integration_id=42, repository="PostHog/posthog", branch="posthog-code/fix")
    assert _resolve_protected_base_branch(context) == "posthog-code/fix"


def test_ensure_repository_on_disk_passes_when_repo_present(mocker) -> None:
    sandbox = mocker.Mock()
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)

    _ensure_repository_on_disk(_context(repository="PostHog/posthog"), sandbox)

    # The precheck must probe the same path the clone writes to.
    assert sandbox_repo_path("PostHog/posthog") in sandbox.execute.call_args.args[0]


def test_ensure_every_repository_is_on_disk(mocker) -> None:
    sandbox = mocker.Mock()
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)

    _ensure_repository_on_disk(
        _context(
            repository="PostHog/posthog",
            state={"repositories": ["PostHog/posthog", "PostHog/posthog-js"]},
        ),
        sandbox,
    )

    assert [call.args[0] for call in sandbox.execute.call_args_list] == [
        f"test -e {sandbox_repo_path('PostHog/posthog')}/.git",
        f"test -d {sandbox_repo_path('PostHog/posthog-js')}",
    ]


def test_ensure_repository_on_disk_fails_non_retryably_when_repo_missing(mocker) -> None:
    # Without this, a run whose repo was never cloned (no snapshot, no GitHub credentials) burns
    # repeated 5-minute health-check timeouts and fails with a misleading "Failed to start agent
    # server" instead of the actual reason.
    sandbox = mocker.Mock()
    sandbox.id = "sandbox-id"
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=1)
    mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(SandboxMissingRepositoryError) as exc_info:
        _ensure_repository_on_disk(_context(repository="PostHog/posthog"), sandbox)

    assert exc_info.value.non_retryable is True
    assert "no checkout" in str(exc_info.value)


def test_ensure_repository_on_disk_skips_repo_less_runs(mocker) -> None:
    sandbox = mocker.Mock()

    _ensure_repository_on_disk(_context(repository=None), sandbox)

    sandbox.execute.assert_not_called()


@pytest.mark.parametrize("access,exit_code", [("posthog-gateway", 1), ("own-subscription", 0), ("own-subscription", 1)])
def test_subscription_compatibility_is_checked_before_launch(mocker, access, exit_code) -> None:
    sandbox = mocker.Mock()
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=exit_code)
    params = _LaunchParams(
        mcp_configs=[],
        relayed_mcp_servers=[],
        actor_user_id=None,
        agentsh_domains=None,
        protected_base_branch=None,
        event_ingest_token=None,
        task_run_session_token=None,
        codex_run_token=None,
        event_ingest_url=None,
        run_policy="{}",
    )
    context = _context(claude_model_access=access)
    if access == "own-subscription" and exit_code != 0:
        with pytest.raises(ProcessTaskFatalError, match="cannot use your Claude plan yet"):
            _invoke_start_agent_server(sandbox, context, params, repo_ready_file=None)
        sandbox.start_agent_server.assert_not_called()
    else:
        _invoke_start_agent_server(sandbox, context, params, repo_ready_file=None)
        sandbox.start_agent_server.assert_called_once()
        assert sandbox.start_agent_server.call_args.kwargs["claude_model_access"] == access


def test_agent_shadow_launches_without_credentials(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.snapshot_restored = False
    sandbox.agent_server_health_url.return_value = "http://127.0.0.1:8080/health"
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)

    assert _launch_agent_shadow(_context(agent_shadow_enabled=True), sandbox) is True
    command = sandbox.execute.call_args.args[0]
    assert "/usr/local/bin/agent-shadow" in command
    assert "/usr/bin/env -i /usr/bin/setsid /usr/local/bin/agent-shadow" in command
    assert "--boot-id run-id" in command
    assert "--timeout 6m" in command
    assert "POSTHOG" not in command


def test_agent_shadow_launch_guards_on_marker_not_its_own_command_line(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.snapshot_restored = False
    sandbox.agent_server_health_url.return_value = "http://127.0.0.1:8080/health"
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)

    assert _launch_agent_shadow(_context(agent_shadow_enabled=True), sandbox) is True
    command = sandbox.execute.call_args.args[0]
    assert "pgrep" not in command
    assert "/tmp/agent-shadow-launched" in command


def test_agent_shadow_launch_recovers_prior_attempt_from_marker(mocker) -> None:
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.current_activity_attempt",
        return_value=2,
    )
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.snapshot_restored = False
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)

    assert _launch_agent_shadow(_context(agent_shadow_enabled=False), sandbox) is True
    assert "head -c 128 /tmp/agent-shadow-launched" in sandbox.execute.call_args.args[0]


@pytest.mark.parametrize(
    "agent_shadow_enabled,exit_code,launched,executed",
    [(True, 0, True, True), (True, 1, False, True), (False, 0, False, False)],
)
def test_agent_shadow_launch_fails_closed_on_nonzero_exit(
    mocker, agent_shadow_enabled: bool, exit_code: int, launched: bool, executed: bool
) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.snapshot_restored = False
    sandbox.agent_server_health_url.return_value = "http://127.0.0.1:8080/health"
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=exit_code)

    assert _launch_agent_shadow(_context(agent_shadow_enabled=agent_shadow_enabled), sandbox) is launched
    assert sandbox.execute.called is executed


def test_agent_shadow_skips_filesystem_snapshot(mocker) -> None:
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.current_activity_attempt",
        return_value=2,
    )
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.snapshot_restored = True
    sandbox.config.resume_snapshot_external_id = None

    assert _launch_agent_shadow(_context(agent_shadow_enabled=True), sandbox) is False
    sandbox.execute.assert_not_called()


def test_agent_shadow_allows_directory_snapshot(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.snapshot_restored = True
    sandbox.config.resume_snapshot_external_id = "im-dir"
    sandbox.agent_server_health_url.return_value = "http://127.0.0.1:8080/health"
    sandbox.execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)

    assert _launch_agent_shadow(_context(agent_shadow_enabled=True), sandbox) is True


def test_agent_shadow_result_is_allowlisted(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(
        stdout=(
            'run-id\n{"contractVersion":1,"bootId":"run-id","outcome":"ready",'
            '"observedReadyMs":120,"productionReadyMs":100,"secret":"ignored"}\n'
        ),
        stderr="",
        exit_code=0,
    )

    assert _read_agent_shadow_result(sandbox, "run-id") == {
        "launched": True,
        "outcome": "ready",
        "observed_ready_ms": 120,
        "production_ready_ms": 100,
    }
    command = sandbox.execute.call_args.args[0]
    assert "head -c 128" in command
    assert "tail -c 65536" in command
    assert "[a]gent-shadow --boot-id run-id" in command


def test_agent_shadow_failed_result_omits_readiness_timings(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(
        stdout=(
            'run-id\n{"contractVersion":1,"bootId":"run-id","outcome":"failed",'
            '"observedReadyMs":120,"productionReadyMs":0,"failureClass":"timeout"}\n'
        ),
        stderr="",
        exit_code=0,
    )

    assert _read_agent_shadow_result(sandbox, "run-id") == {
        "launched": True,
        "outcome": "failed",
        "failure_class": "timeout",
    }


def test_agent_shadow_result_rejects_another_boot(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(
        stdout='run-id\n{"contractVersion":1,"bootId":"other-run","outcome":"ready"}\n',
        stderr="",
        exit_code=0,
    )

    assert _read_agent_shadow_result(sandbox, "run-id") == {"launched": True}


@pytest.mark.parametrize(
    "stdout,expected",
    [
        ("run-id\ntimed_out\n", {"launched": True, "timed_out": True}),
        ("run-id\nno_output\n", {"launched": True, "failure_class": "no_output"}),
        (
            "run-id\nno_output\n/usr/local/bin/agent-shadow: Exec format error\n",
            {"launched": True, "failure_class": "no_output"},
        ),
    ],
)
def test_agent_shadow_result_reports_sentinel_outcomes(mocker, stdout, expected) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(stdout=stdout, stderr="", exit_code=0)

    assert _read_agent_shadow_result(sandbox, "run-id") == expected


@pytest.mark.parametrize("payload", ["null", "true", "1", "[]", '"value"'])
def test_agent_shadow_result_ignores_non_object_json(mocker, payload) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(
        stdout=f"run-id\n{payload}\n",
        stderr="",
        exit_code=0,
    )

    assert _read_agent_shadow_result(sandbox, "run-id") == {"launched": True}


def test_agent_shadow_result_rejects_stale_launch_marker(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(
        stdout='other-run\n{"contractVersion":1,"bootId":"run-id","outcome":"ready"}\n',
        stderr="",
        exit_code=0,
    )

    assert _read_agent_shadow_result(sandbox, "run-id") == {}


async def test_collect_agent_shadow_result_reads_after_startup(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    read_result = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._read_agent_shadow_result",
        return_value={"launched": True, "outcome": "ready"},
    )

    result = await collect_agent_shadow_result(CollectAgentShadowResultInput(sandbox_id="sandbox-id", run_id="run-id"))

    assert result == {"launched": True, "outcome": "ready"}
    read_result.assert_called_once_with(sandbox, "run-id")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("codex_model_access", "expected_codex_run_token"),
    [("posthog-gateway", None), ("own-subscription", "codex-run-token")],
)
async def test_start_agent_server_uses_captured_sandbox_event_ingest_flag(
    mocker, codex_model_access, expected_codex_run_token
) -> None:
    context = _context(
        sandbox_event_ingest_enabled=True,
        state={"mcp_builtin_agent_key": "scout", "runtime_adapter": "codex"},
        codex_model_access=codex_model_access,
    )
    sandbox = mocker.Mock()
    sandbox.execute.return_value.stdout = ""
    sandbox.execute.return_value.stderr = ""
    sandbox.execute.return_value.exit_code = 0
    sandbox.start_agent_server.return_value = 125
    sandbox.read_agent_server_boot_metrics.return_value = (None, {})
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")
    task = mocker.Mock(
        created_by_id=None,
        team_id=1,
        internal=True,
        stored_profile=None,
        origin_product="support_reply",
        mcp_builtin_agent_key="support",
        mcp_credential_owner_id=17,
        mcp_gateway_server_allowlist=["srv-1"],
    )
    task_queryset = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.Task.objects.select_related"
    ).return_value
    task_queryset.get.return_value = task
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.create_oauth_access_token_for_run",
        return_value="oauth-token",
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_ph_mcp_configs",
        return_value=[],
    )
    get_user_mcp_configs = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_user_mcp_server_configs",
        return_value=UserMcpServerConfigs(configs=[]),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.objects.filter",
    ).return_value.first.return_value = mocker.Mock(state={}, imported_mcp_servers=None)
    create_event_ingest_token = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.create_sandbox_event_ingest_token",
        return_value="event-ingest-token",
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.create_codex_subscription_run_token",
        return_value="codex-run-token",
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._launch_agent_shadow",
        return_value=True,
    )
    shadow_result_reader = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._read_agent_shadow_result"
    )

    result = await start_agent_server(
        StartAgentServerInput(
            context=context,
            sandbox_id="sandbox-id",
            sandbox_url="https://sandbox.example",
            sandbox_connect_token="connect-token",
        )
    )

    assert result.sandbox_url == "https://sandbox.example"
    assert result.connect_token == "connect-token"
    assert result.shadow_launched is True
    shadow_result_reader.assert_not_called()
    create_event_ingest_token.assert_called_once()
    assert create_event_ingest_token.call_args.kwargs == {
        "sandbox_id": "sandbox-id",
        "stream_generation": context.stream_generation,
    }
    task_queryset.get.assert_called_once_with(id="task-id")
    get_user_mcp_configs.assert_called_once_with(
        token="oauth-token",
        team_id=1,
        user_id=None,
        include_personal=False,
        interaction_origin=None,
        slack_reply_context=False,
        allowed_installation_ids=None,
        origin_product="support_reply",
        task_agent_key="support",
        credential_owner_id=17,
        allowed_gateway_server_ids=["srv-1"],
        profile=None,
    )
    sandbox.start_agent_server.assert_called_once()
    sandbox.wait_for_agent_server_ready.assert_not_called()
    assert sandbox.start_agent_server.call_args.kwargs["wait_for_health"] is True
    assert result.health_poll_ms == 125
    assert sandbox.start_agent_server.call_args.kwargs["event_ingest_token"] == "event-ingest-token"
    assert sandbox.start_agent_server.call_args.kwargs["codex_run_token"] == expected_codex_run_token


def _mock_plain_launch(mocker) -> MagicMock:
    sandbox = mocker.Mock()
    sandbox.execute.return_value.stdout = ""
    sandbox.execute.return_value.stderr = ""
    sandbox.read_agent_server_boot_metrics.return_value = (None, {})
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_class_for_sandbox_id",
        **{"return_value.get_by_id.return_value": sandbox},
    )
    mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.Task.objects.select_related"
    ).return_value.get.return_value = mocker.Mock(
        created_by_id=None,
        team_id=1,
        internal=False,
        stored_profile=None,
        origin_product="user_created",
        mcp_builtin_agent_key=None,
        mcp_credential_owner_id=None,
        mcp_gateway_server_allowlist=None,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.create_oauth_access_token_for_run",
        return_value="oauth-token",
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_sandbox_ph_mcp_configs",
        return_value=[],
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.get_user_mcp_server_configs",
        return_value=UserMcpServerConfigs(configs=[]),
    )
    return sandbox


async def test_start_agent_server_forwards_imported_and_relayed_mcp_servers(mocker) -> None:
    context = _context()
    sandbox = _mock_plain_launch(mocker)
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.objects.filter",
    ).return_value.first.return_value = mocker.Mock(
        state={},
        imported_mcp_servers=[
            {"type": "http", "name": "linear", "url": "https://mcp.linear.app", "headers": []},
        ],
        relayed_mcp_servers=[{"name": "slack"}],
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.create_sandbox_event_ingest_token",
        return_value="event-ingest-token",
    )

    await start_agent_server(
        StartAgentServerInput(
            context=context,
            sandbox_id="sandbox-id",
            sandbox_url="https://sandbox.example",
            sandbox_connect_token="connect-token",
        )
    )

    sandbox.start_agent_server.assert_called_once()
    kwargs = sandbox.start_agent_server.call_args.kwargs
    assert [config.name for config in kwargs["mcp_configs"]] == ["linear"]
    assert kwargs["relayed_mcp_servers"] == ["slack"]


async def test_start_agent_server_passes_initial_permission_mode(mocker) -> None:
    context = _context(state={"initial_permission_mode": "plan"})
    sandbox = _mock_plain_launch(mocker)
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.TaskRun.objects.filter"
    ).return_value.first.return_value = mocker.Mock(state={}, imported_mcp_servers=None)

    await start_agent_server(
        StartAgentServerInput(
            context=context,
            sandbox_id="sandbox-id",
            sandbox_url="https://sandbox.example",
            sandbox_connect_token="connect-token",
        )
    )

    sandbox.start_agent_server.assert_called_once()
    assert sandbox.start_agent_server.call_args.kwargs["initial_permission_mode"] == "plan"


@pytest.mark.parametrize(
    ("stdout", "expected_message"),
    [
        ("line one\nline two\n", "agent-server log tail:\nline one\nline two"),
        ("", "agent-server log tail: empty. The agent-server wrote nothing to /tmp/agent-server.log."),
    ],
)
def test_emit_agent_server_log_tail_reports_empty_log(mocker, stdout, expected_message) -> None:
    context = _context()
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.return_value = ExecutionResult(stdout=stdout, stderr="", exit_code=0)
    emit = mocker.patch("products.tasks.backend.temporal.process_task.activities.start_agent_server.emit_agent_log")

    _emit_agent_server_log_tail(context, sandbox)

    emit.assert_called_once_with(context.run_id, "debug", expected_message)


def _baked_context(
    *,
    baked_repo_clone_enabled: bool = True,
    custom_image_name: str | None = DEV_STACK_IMAGE_NAME,
    repository: str | None = "posthog/posthog",
) -> TaskProcessingContext:
    context = _context(repository=repository)
    context.baked_repo_clone_enabled = baked_repo_clone_enabled
    context.custom_image_name = custom_image_name
    return context


@pytest.mark.parametrize(
    "baked_repo_clone_enabled,custom_image_name,repository,expects_unset",
    [
        (True, DEV_STACK_IMAGE_NAME, "posthog/posthog", True),
        (False, DEV_STACK_IMAGE_NAME, "posthog/posthog", False),
        (True, "team-custom-image", "posthog/posthog", False),
        (True, None, "posthog/posthog", False),
        (True, DEV_STACK_IMAGE_NAME, None, False),
    ],
)
def test_restore_native_git_stat_checks_only_runs_for_baked_checkouts(
    mocker, baked_repo_clone_enabled, custom_image_name, repository, expects_unset
) -> None:
    sandbox = mocker.Mock(id="sandbox-id")

    _restore_native_git_stat_checks(
        _baked_context(
            baked_repo_clone_enabled=baked_repo_clone_enabled,
            custom_image_name=custom_image_name,
            repository=repository,
        ),
        sandbox,
    )

    assert sandbox.execute.called is expects_unset


def test_restore_native_git_stat_checks_unsets_both_settings_in_the_repository(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")

    _restore_native_git_stat_checks(_baked_context(), sandbox)

    repo_path = sandbox_repo_path("posthog/posthog")
    assert sandbox.execute.call_args.args[0] == (
        f"git -C {repo_path} config --unset core.checkStat; git -C {repo_path} config --unset core.trustctime; true"
    )


def test_post_ready_step_survives_a_failing_git_settings_restore(mocker) -> None:
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.execute.side_effect = RuntimeError("sandbox gone")
    emit_agent_server = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server._emit_agent_server_log_tail"
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.start_agent_server.threading.Thread",
        side_effect=lambda target, **kwargs: mocker.Mock(start=target),
    )

    _spawn_post_ready_diagnostics(_baked_context(), sandbox, None)

    emit_agent_server.assert_called_once()
