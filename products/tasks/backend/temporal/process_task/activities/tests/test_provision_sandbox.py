import os
import sys
import socket
import asyncio
import subprocess
import dataclasses
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path

import pytest
from unittest.mock import MagicMock

from django.test import override_settings

from asgiref.sync import async_to_sync

from posthog.integrations import RepositoryCache
from posthog.models.github_integration_base import INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY
from posthog.models.integration import GitLabIntegrationError, Integration
from posthog.temporal.common.posthog_client import is_expected_activity_failure
from posthog.test.waiting import wait_until

from products.tasks.backend.constants import DEFAULT_SANDBOX_WORKING_DIR, RESUME_SNAPSHOT_KIND
from products.tasks.backend.exceptions import (
    ActiveSessionCapError,
    ComputeBillingLimitError,
    CredentialUnavailableError,
    OrganizationExecutionError,
    ProcessTaskTransientError,
    RepositoryAccessError,
    RepositoryCloneError,
    SandboxCleanupError,
    SandboxRateLimitedError,
)
from products.tasks.backend.logic.services.docker_sandbox import DockerSandbox
from products.tasks.backend.logic.services.sandbox import ExecutionResult, SandboxTemplate
from products.tasks.backend.logic.services.sandbox_housekeeping import SandboxHousekeeping
from products.tasks.backend.logic.services.warm import SandboxWarmer
from products.tasks.backend.models import Task
from products.tasks.backend.temporal.metrics import modal_sandbox_backend_label, resume_mode_label
from products.tasks.backend.temporal.process_task.activities import provision_sandbox as provision_sandbox_module
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import (
    CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY,
    TaskProcessingContext,
)
from products.tasks.backend.temporal.process_task.activities.provision_sandbox import (
    CloneRepositoryInSandboxInput,
    CreateSandboxForRepositoryInput,
    CreateSandboxForRepositoryOutput,
    PrepareSandboxForRepositoryOutput,
    _prepare_posthog_desktop_cloud_task,
    _prewarmed_resume_needs_fresh_agent,
    _sandbox_image_kind,
    clone_repository_in_sandbox,
    create_sandbox_for_repository,
)
from products.tasks.backend.temporal.process_task.utils import PrAuthorshipMode


@pytest.fixture(autouse=True)
def organization_state(mocker):
    teams = mocker.patch("products.tasks.backend.temporal.process_task.organization.Team.objects.filter")
    state = teams.return_value.values_list.return_value.first
    state.return_value = (False, True)
    return state


def _context_for_desktop_bootstrap(
    *, image_name: str | None = "posthog-dev-stack", warm_enabled: bool = True
) -> TaskProcessingContext:
    return TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        state={},
        custom_image_name=image_name,
        desktop_workspace_warm_enabled=warm_enabled,
    )


@pytest.mark.parametrize("is_trial", [False, True])
@override_settings(
    DEBUG=False,
    SANDBOX_AGENT_OTEL_LOGS_URL="https://telemetry.example/logs",
    SANDBOX_AGENT_OTEL_LOGS_TOKEN="synthetic-token",
)
def test_private_trial_keeps_the_pinned_model_without_agent_telemetry(mocker, is_trial: bool) -> None:
    context = _context_for_desktop_bootstrap()
    context.agent_otel_telemetry_enabled = True
    for name in ("run_gateway_env_vars", "mcp_exec_skills_env_vars", "get_git_identity_env_vars"):
        mocker.patch.object(provision_sandbox_module, name, return_value={})
    mocker.patch.object(provision_sandbox_module, "get_sandbox_jwt_public_key", return_value="public-key")

    task = mocker.Mock(is_scout_experiment=is_trial)
    environment = provision_sandbox_module._build_environment_variables(context, task, "", "fake-token")

    assert environment.get("POSTHOG_DISABLE_MODEL_FALLBACK") == ("1" if is_trial else None)
    assert environment.get("POSTHOG_AGENT_OTEL_LOGS_TOKEN") == (None if is_trial else "synthetic-token")


@pytest.mark.parametrize(
    "github_token, gitlab_token, expected",
    [
        ("gh-token", "", {"GH_TOKEN": "gh-token", "GITLAB_TOKEN": None, "POSTHOG_GIT_PROVIDER": None}),
        ("", "gl-token", {"GH_TOKEN": None, "GITLAB_TOKEN": "gl-token", "POSTHOG_GIT_PROVIDER": "gitlab"}),
    ],
    ids=["github", "gitlab"],
)
def test_environment_variables_name_the_git_provider(mocker, github_token, gitlab_token, expected) -> None:
    for name in ("run_gateway_env_vars", "mcp_exec_skills_env_vars", "get_git_identity_env_vars"):
        mocker.patch.object(provision_sandbox_module, name, return_value={})
    mocker.patch.object(provision_sandbox_module, "get_sandbox_jwt_public_key", return_value="public-key")

    environment = provision_sandbox_module._build_environment_variables(
        _context_for_desktop_bootstrap(),
        mocker.Mock(is_scout_experiment=False),
        github_token,
        "fake-token",
        gitlab_token,
    )

    assert {key: environment.get(key) for key in expected} == expected


@pytest.mark.parametrize("source", ["context", "state"])
def test_git_egress_never_resolves_or_injects_a_guest_github_token(mocker, source: str) -> None:
    context = _context_for_desktop_bootstrap()
    context.agent_egress_git_reads = source == "context"
    context.state = {"agent_egress_git_reads": source == "state", "github_read_access": True}
    mocker.patch.object(provision_sandbox_module, "get_readonly_github_token", side_effect=AssertionError("guest mint"))
    for name in ("run_gateway_env_vars", "mcp_exec_skills_env_vars", "get_git_identity_env_vars"):
        mocker.patch.object(provision_sandbox_module, name, return_value={})
    mocker.patch.object(provision_sandbox_module, "get_sandbox_jwt_public_key", return_value="public-key")
    task = mocker.Mock(is_scout_experiment=False)
    token = provision_sandbox_module._resolve_sandbox_github_token(
        context, task=task, actor_user=None, repository=context.repository, has_repo=True
    )
    environment = provision_sandbox_module._build_environment_variables(
        context, task, "synthetic-upstream", "fake-token"
    )
    assert token == ""
    assert "GITHUB_TOKEN" not in environment
    assert "GH_TOKEN" not in environment


@pytest.mark.parametrize(
    "check, expected",
    [
        (True, "glpat-synthetic"),
        (False, CredentialUnavailableError),
        (GitLabIntegrationError("rate limited", transient=True), ProcessTaskTransientError),
        (GitLabIntegrationError("revoked"), CredentialUnavailableError),
    ],
    ids=["project_token", "broader_token", "gitlab_unavailable", "revoked_token"],
)
def test_gitlab_token_reaches_the_sandbox_only_when_bound_to_the_project(mocker, check, expected) -> None:
    context = _context_for_desktop_bootstrap()
    context.repository_integration_id = 5
    mocker.patch.object(provision_sandbox_module.IntegrationManager.gitlab.token, "get", return_value=mocker.Mock())
    gitlab = mocker.Mock()
    if isinstance(check, Exception):
        gitlab.token_reaches_only_connected_project.side_effect = check
    else:
        gitlab.token_reaches_only_connected_project.return_value = check
    gitlab.credentials.access_token.return_value.token = "glpat-synthetic"
    mocker.patch.object(provision_sandbox_module, "GitLabIntegration", return_value=gitlab)

    if isinstance(expected, str):
        assert provision_sandbox_module._resolve_sandbox_gitlab_token(context) == expected
    else:
        with pytest.raises(expected):
            provision_sandbox_module._resolve_sandbox_gitlab_token(context)
        gitlab.credentials.access_token.assert_not_called()


class _ShellSandbox:
    def __init__(self, env: dict[str, str]) -> None:
        self.config = type("Config", (), {"image_fallback": None})()
        self.env = env

    def execute(self, command: str, timeout_seconds: int) -> ExecutionResult:
        result = subprocess.run(["sh", "-c", command], env=self.env, capture_output=True, text=True, timeout=10)
        return ExecutionResult(stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode)


@pytest.fixture
def desktop_bootstrap_shell(mocker, tmp_path):
    repo = tmp_path / "repo"
    (repo / "products" / "desktop" / "scripts").mkdir(parents=True)
    (repo / "products" / "desktop" / "scripts" / "wait-cloud-task-bootstrap.sh").touch()
    state_dir = tmp_path / "state"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pnpm = fake_bin / "pnpm"
    pnpm.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/calls\n'
        f"while [ ! -f {tmp_path}/release ]; do sleep 0.05; done\n"
        f"exit $(cat {tmp_path}/release)\n"
    )
    pnpm.chmod(0o755)
    mocker.patch.object(provision_sandbox_module, "sandbox_repo_path", return_value=str(repo))
    mocker.patch.object(provision_sandbox_module, "DESKTOP_BOOTSTRAP_STATE_DIR", str(state_dir))
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "POSTHOG_DESKTOP_BOOTSTRAP_STATE_DIR": str(state_dir),
    }
    return _ShellSandbox(env), tmp_path


def _wait_for_desktop_bootstrap(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = Path(__file__).parents[7] / "products/desktop/scripts/wait-cloud-task-bootstrap.sh"
    return subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize(
    "pnpm_exit_code, build_timeout_seconds, expected_exit_code",
    [(0, 60, 0), (3, 60, 3), (None, 1, 124)],
)
def test_desktop_bootstrap_runs_detached_and_reports_its_exit_code(
    mocker, desktop_bootstrap_shell, pnpm_exit_code, build_timeout_seconds, expected_exit_code
):
    sandbox, tmp_path = desktop_bootstrap_shell
    mocker.patch.object(provision_sandbox_module, "DESKTOP_BOOTSTRAP_TIMEOUT_SECONDS", build_timeout_seconds)

    _prepare_posthog_desktop_cloud_task(_context_for_desktop_bootstrap(), sandbox, "PostHog/posthog")
    assert (tmp_path / "state" / "started").exists()
    if pnpm_exit_code is not None:
        (tmp_path / "release").write_text(str(pnpm_exit_code))
    waited = _wait_for_desktop_bootstrap(sandbox.env)

    assert (tmp_path / "calls").read_text() == "bootstrap:cloud-task\n"
    assert waited.returncode == expected_exit_code, waited.stderr


def test_desktop_bootstrap_relaunch_replaces_a_running_build(desktop_bootstrap_shell):
    sandbox, tmp_path = desktop_bootstrap_shell

    _prepare_posthog_desktop_cloud_task(_context_for_desktop_bootstrap(), sandbox, "posthog/posthog")
    first_launcher = int((tmp_path / "state" / "launcher.pid").read_text())
    calls = tmp_path / "calls"
    wait_until(lambda: calls.exists() and calls.read_text() == "bootstrap:cloud-task\n")
    _prepare_posthog_desktop_cloud_task(_context_for_desktop_bootstrap(), sandbox, "posthog/posthog")
    (tmp_path / "release").write_text("0")
    waited = _wait_for_desktop_bootstrap(sandbox.env)

    assert waited.returncode == 0, waited.stderr
    assert (tmp_path / "calls").read_text() == "bootstrap:cloud-task\nbootstrap:cloud-task\n"
    assert not Path(f"/proc/{first_launcher}").exists()


def test_desktop_bootstrap_skips_a_branch_without_the_wait_script(desktop_bootstrap_shell):
    sandbox, tmp_path = desktop_bootstrap_shell
    (tmp_path / "repo" / "products" / "desktop" / "scripts" / "wait-cloud-task-bootstrap.sh").unlink()

    _prepare_posthog_desktop_cloud_task(_context_for_desktop_bootstrap(), sandbox, "posthog/posthog")

    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "calls").exists()


def test_wait_for_desktop_bootstrap_reports_when_nothing_was_launched(tmp_path):
    env = {**os.environ, "POSTHOG_DESKTOP_BOOTSTRAP_STATE_DIR": str(tmp_path / "missing")}

    assert _wait_for_desktop_bootstrap(env).returncode == 2


@pytest.mark.parametrize(
    "image_name, repository, image_fallback",
    [
        (None, "posthog/posthog", None),
        ("team-image", "posthog/posthog", None),
        ("posthog-dev-stack", "posthog/posthog-js", None),
        ("posthog-dev-stack", "posthog/posthog", "custom image -> base image"),
    ],
)
def test_skips_desktop_workspace_preparation_for_other_images_repositories_and_fallbacks(
    mocker, image_name, repository, image_fallback
):
    sandbox = mocker.Mock()
    sandbox.config.image_fallback = image_fallback

    _prepare_posthog_desktop_cloud_task(
        _context_for_desktop_bootstrap(image_name=image_name),
        sandbox,
        repository,
    )

    sandbox.execute.assert_not_called()


def test_skips_desktop_workspace_preparation_when_warm_flag_is_off(mocker):
    sandbox = mocker.Mock()
    sandbox.config.image_fallback = None

    _prepare_posthog_desktop_cloud_task(
        _context_for_desktop_bootstrap(warm_enabled=False),
        sandbox,
        "posthog/posthog",
    )

    sandbox.execute.assert_not_called()


@pytest.mark.parametrize(
    "execute_behavior",
    [
        {"return_value": ExecutionResult(stdout="", stderr="no space left", exit_code=1)},
        {"side_effect": RuntimeError("sandbox exec failed")},
    ],
)
def test_desktop_bootstrap_launch_failure_does_not_fail_the_run(mocker, execute_behavior):
    sandbox = mocker.Mock()
    sandbox.config.image_fallback = None
    sandbox.execute.configure_mock(**execute_behavior)

    _prepare_posthog_desktop_cloud_task(_context_for_desktop_bootstrap(), sandbox, "posthog/posthog")


@pytest.mark.parametrize(
    "image_source, custom_image_name, expected",
    [
        ("custom_image", "posthog-dev-stack", "dev_stack"),
        ("custom_image", "team-image", "custom"),
        ("resume_snapshot", "posthog-dev-stack", "resume_snapshot"),
        ("repository_snapshot", None, "repository_snapshot"),
        ("base_image", None, "base"),
    ],
)
def test_sandbox_image_kind(image_source: str, custom_image_name: str | None, expected: str) -> None:
    assert _sandbox_image_kind(image_source, custom_image_name) == expected


@pytest.mark.parametrize(
    "task_runtime, snapshot_id, snapshot_external_id, state, capability, expected",
    [
        (
            Task.Runtime.ACP,
            "snapshot-row-1",
            None,
            {"prewarmed": True, "resume_from_run_id": "previous-run"},
            False,
            True,
        ),
        (
            Task.Runtime.ACP,
            "snapshot-row-1",
            None,
            {"prewarmed": True, "resume_from_run_id": "previous-run"},
            True,
            False,
        ),
        (
            Task.Runtime.ACP,
            None,
            "snapshot-1",
            {"prewarmed": True, "resume_from_run_id": "previous-run"},
            False,
            False,
        ),
        (
            Task.Runtime.ACP,
            "snapshot-row-1",
            None,
            {"resume_from_run_id": "previous-run"},
            False,
            False,
        ),
        (
            Task.Runtime.PI,
            "snapshot-row-1",
            None,
            {"prewarmed": True, "resume_from_run_id": "previous-run"},
            False,
            False,
        ),
    ],
)
def test_old_full_snapshot_agent_is_rejected_only_for_prewarmed_resume(
    mocker, task_runtime, snapshot_id, snapshot_external_id, state, capability, expected
):
    context = _context_for_desktop_bootstrap()
    context.task_runtime = task_runtime
    context.state = state
    prepared = PrepareSandboxForRepositoryOutput(
        sandbox_name="task-sandbox-task-id",
        repository="posthog/posthog",
        github_token="",
        branch=None,
        environment_variables={},
        snapshot_id=snapshot_id,
        snapshot_external_id=snapshot_external_id,
        used_snapshot=True,
        should_create_snapshot=False,
        shallow_clone=True,
        image_source="resume_snapshot",
        image_source_label="resume snapshot snapshot-1",
    )
    sandbox = mocker.Mock()
    sandbox.agent_server_supports_prewarmed_resume_message_driven.return_value = capability

    assert _prewarmed_resume_needs_fresh_agent(context, prepared, sandbox, used_snapshot=True) is expected


@pytest.mark.parametrize(
    ("value", "profile_value", "expected"),
    [(None, None, "v2"), ("0", None, "v1"), ("1", False, "v2"), (None, False, "v1")],
)
def test_modal_sandbox_backend_label(
    monkeypatch: pytest.MonkeyPatch, value: str | None, profile_value: bool | None, expected: str
) -> None:
    monkeypatch.setattr("modal.config._profile", "test")
    monkeypatch.setattr(
        "modal.config._user_config", {"test": {"sandbox_v2": profile_value}} if profile_value is not None else {}
    )
    if value is None:
        monkeypatch.delenv("MODAL_SANDBOX_V2", raising=False)
    else:
        monkeypatch.setenv("MODAL_SANDBOX_V2", value)

    assert modal_sandbox_backend_label() == expected


@pytest.mark.parametrize(
    ("same_run_resume", "using_modal_snapshot", "from_import_run", "expected"),
    [
        (True, False, False, "same_run"),
        (True, True, False, "same_run_and_snapshot"),
        (False, True, False, "snapshot_only"),
        (False, False, False, "neither"),
        (False, False, True, "imported_transcript"),
        (False, True, True, "snapshot_only"),
    ],
)
def test_resume_mode_label(
    same_run_resume: bool, using_modal_snapshot: bool, from_import_run: bool, expected: str
) -> None:
    assert (
        resume_mode_label(
            same_run_resume=same_run_resume,
            using_modal_snapshot=using_modal_snapshot,
            from_import_run=from_import_run,
        )
        == expected
    )


@pytest.mark.asyncio
@override_settings(SANDBOX_PROVIDER="docker")
async def test_create_sandbox_cancellation_stops_docker_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provision_sandbox_module.activity, "heartbeat", lambda: None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(5)
        port = server.getsockname()[1]
        command = [
            sys.executable,
            "-c",
            (
                "import os, socket, threading; "
                f"client = socket.create_connection(('127.0.0.1', {port})); "
                "client.sendall(f'{os.getpid()}\\n'.encode()); "
                "threading.Event().wait()"
            ),
        ]

        async def run_docker_subprocess(_input: CreateSandboxForRepositoryInput) -> CreateSandboxForRepositoryOutput:
            await asyncio.to_thread(DockerSandbox._run, command)
            raise AssertionError("cancelled Docker subprocess returned")

        monkeypatch.setattr(provision_sandbox_module, "_create_sandbox_for_repository", run_docker_subprocess)
        input = CreateSandboxForRepositoryInput(
            context=TaskProcessingContext(
                task_id="task-id",
                run_id="run-id",
                team_id=1,
                team_uuid="team-uuid",
                organization_id="organization-id",
                github_integration_id=None,
                repository=None,
                distinct_id="distinct-id",
                state={},
            ),
            prepared=PrepareSandboxForRepositoryOutput(
                sandbox_name="task-sandbox-task-id",
                repository=None,
                github_token="",
                branch=None,
                environment_variables={},
                snapshot_id=None,
                snapshot_external_id=None,
                used_snapshot=False,
                should_create_snapshot=True,
                shallow_clone=True,
                image_source="docker_base_image",
                image_source_label="local Docker sandbox image",
            ),
        )

        activity_task = asyncio.create_task(create_sandbox_for_repository(input))
        connection, _ = await asyncio.to_thread(server.accept)
        with connection, connection.makefile("r") as stream:
            child_pid = int(await asyncio.to_thread(stream.readline))

        activity_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await activity_task

    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.parametrize(
    "state, expected_branch",
    [
        ({"resume_from_run_id": "previous-run-id"}, "feature-branch"),
        ({"same_run_resume": True}, "feature-branch"),
        ({}, None),
    ],
)
@pytest.mark.parametrize("baked_repo_clone_enabled", [True, False])
def test_clone_repository_uses_saved_branch_only_for_resumes(
    mocker, activity_environment, state, expected_branch, baked_repo_clone_enabled
):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        origin_product=Task.OriginProduct.SIGNAL_REPORT,
        state=state,
        _branch="feature-branch",
        baked_repo_clone_enabled=baked_repo_clone_enabled,
    )
    sandbox = mocker.Mock()
    sandbox.clone_repository.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.posthoganalytics.feature_enabled",
        return_value=True,
    )

    async_to_sync(activity_environment.run)(
        clone_repository_in_sandbox,
        CloneRepositoryInSandboxInput(
            context=context,
            sandbox_id="sandbox-id",
            repository="posthog/posthog",
            github_token="github-token",
            shallow_clone=True,
        ),
    )

    sandbox.clone_repository.assert_called_once_with(
        "posthog/posthog",
        github_token="github-token",
        shallow=True,
        branch=expected_branch,
        blobless=True,
        baked_repo_clone=baked_repo_clone_enabled,
        gitlab_token="",
    )


def test_resume_clone_falls_back_to_default_branch_when_saved_branch_is_missing(mocker, activity_environment):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        state={"resume_from_run_id": "previous-run-id"},
        _branch="branch-from-a-sibling-repository",
    )
    sandbox = mocker.Mock()
    sandbox.clone_repository.side_effect = [
        ExecutionResult(
            stdout="",
            stderr=(
                "warning: Could not find remote branch branch-from-a-sibling-repository to clone.\n"
                "fatal: Remote branch branch-from-a-sibling-repository not found in upstream origin"
            ),
            exit_code=128,
        ),
        ExecutionResult(stdout="", stderr="", exit_code=0),
    ]
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )

    async_to_sync(activity_environment.run)(
        clone_repository_in_sandbox,
        CloneRepositoryInSandboxInput(
            context=context,
            sandbox_id="sandbox-id",
            repository="posthog/posthog",
            github_token="github-token",
            shallow_clone=True,
        ),
    )

    assert sandbox.clone_repository.call_args_list == [
        mocker.call(
            "posthog/posthog",
            github_token="github-token",
            shallow=True,
            branch="branch-from-a-sibling-repository",
            blobless=False,
            baked_repo_clone=False,
            gitlab_token="",
        ),
        mocker.call(
            "posthog/posthog",
            github_token="github-token",
            shallow=True,
            branch=None,
            blobless=False,
            baked_repo_clone=False,
            gitlab_token="",
        ),
    ]


def test_clone_records_fetch_and_checkout_phases_from_clone_output(mocker, activity_environment):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        origin_product=Task.OriginProduct.USER_CREATED,
    )
    sandbox = mocker.Mock()
    sandbox.clone_repository.return_value = ExecutionResult(
        stdout="clone_phases_ms mode=baked fetch=6012 checkout=640\n", stderr="", exit_code=0
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )
    record_phases = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.record_repository_clone_phases_ms"
    )

    async_to_sync(activity_environment.run)(
        clone_repository_in_sandbox,
        CloneRepositoryInSandboxInput(
            context=context,
            sandbox_id="sandbox-id",
            repository="posthog/posthog",
            github_token="github-token",
            shallow_clone=True,
        ),
    )

    record_phases.assert_called_once_with(
        "baked",
        {"fetch": 6012, "checkout": 640},
        origin_product=Task.OriginProduct.USER_CREATED,
        runtime=mocker.ANY,
    )


def test_clone_failure_records_failed_latency_and_captures_command_result(mocker, activity_environment):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        state={},
    )
    sandbox = mocker.Mock()
    sandbox.clone_repository.return_value = ExecutionResult(
        stdout="clone output",
        stderr="",
        exit_code=124,
        error="execution stopped",
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )
    metric_meter = mocker.patch("products.tasks.backend.temporal.metrics._metric_meter")
    capture_exception = mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(RepositoryCloneError) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox,
            CloneRepositoryInSandboxInput(
                context=context,
                sandbox_id="sandbox-id",
                repository="posthog/posthog",
                github_token="github-token",
                shallow_clone=True,
            ),
        )

    assert "Could not clone posthog/posthog (git exited with code 124)" in str(error.value)
    assert error.value.context == {
        "repository": "posthog/posthog",
        "sandbox_id": "sandbox-id",
        "exit_code": 124,
        "has_github_token": True,
        "stderr": "",
        "stdout": "clone output",
        "error": "execution stopped",
        "team": "array",
    }
    clone_samples = [args.args[0] for args in metric_meter.call_args_list if args.args[0]["step"] == "repository_clone"]
    assert clone_samples == [
        {
            "step": "repository_clone",
            "used_snapshot": "false",
            "status": "FAILED",
            "runtime": "gvisor",
            "sandbox_backend": "modal",
        }
    ]
    assert str(capture_exception.call_args.args[0]) == "clone output"


@pytest.mark.parametrize(
    "stderr, expected_error, attempt, retry_delay",
    [
        (
            "Cloning into 'repo'...\nfatal: could not read Username for 'https://github.com': No such device or address\n",
            RepositoryCloneError,
            1,
            1,
        ),
        (
            "Cloning into 'repo'...\nremote: Repository not found.\nfatal: repository 'https://github.com/acme/repo.git/' not found\n",
            RepositoryCloneError,
            1,
            1,
        ),
        (
            "fatal: Authentication failed for 'https://github.com/example/repo.git/'\n",
            RepositoryCloneError,
            3,
            16,
        ),
        (
            "fatal: unable to access 'https://github.com/acme/repo.git/': The requested URL returned error: 403\n",
            RepositoryCloneError,
            1,
            1,
        ),
        (
            "fatal: unable to access 'https://github.com/acme/repo.git/': The requested URL returned error: 404\n",
            RepositoryCloneError,
            1,
            1,
        ),
        (
            "Cloning into 'repo'...\nfatal: unable to access 'https://github.com/acme/repo.git/': Could not resolve host: github.com\n",
            RepositoryCloneError,
            1,
            1,
        ),
        *[
            (
                "error: RPC failed; HTTP 404",
                RepositoryCloneError,
                attempt,
                delay,
            )
            for attempt, delay in [(1, 1), (2, 2), (3, 16), (4, 32), (5, 64), (6, None)]
        ],
    ],
)
def test_clone_failures_without_installation_marker_remain_retryable(
    mocker, activity_environment, stderr, expected_error, attempt, retry_delay
):
    activity_environment.info = dataclasses.replace(activity_environment.info, attempt=attempt)
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="acme/repo",
        distinct_id="distinct-id",
        state={},
    )
    sandbox = mocker.Mock()
    sandbox.clone_repository.return_value = ExecutionResult(stdout="", stderr=stderr, exit_code=128, error=None)
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )
    mocker.patch.object(provision_sandbox_module, "_reresolve_sandbox_github_token", return_value="")
    capture_exception = mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(expected_error) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox,
            CloneRepositoryInSandboxInput(
                context=context,
                sandbox_id="sandbox-id",
                repository="acme/repo",
                github_token="",
                shallow_clone=True,
            ),
        )

    assert error.value.non_retryable is False
    assert is_expected_activity_failure(error.value) is False
    assert capture_exception.called
    assert error.value.next_retry_delay == (timedelta(seconds=retry_delay) if retry_delay is not None else None)


@pytest.mark.parametrize(
    "failure, expected_error",
    [
        ("fatal: Authentication failed for", RepositoryCloneError),
        ("remote: Repository not found.", RepositoryCloneError),
    ],
)
def test_clone_failure_diagnostics_redact_credentials_before_truncation(
    mocker, activity_environment, failure, expected_error
) -> None:
    token = "fake-clone-credential-for-test"
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="example/repo",
        distinct_id="distinct-id",
        state={},
    )
    sandbox = mocker.Mock()
    sandbox.clone_repository.return_value = ExecutionResult(
        stdout="x" * 490 + token,
        stderr=f"{failure} https://x-access-token:{token}@github.com/example/repo.git/",
        exit_code=128,
        error="https://x-access-token:fake-other-credential@github.com/example/repo.git/ " + "x" * 600,
    )
    mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.provision_sandbox.get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )
    mocker.patch.object(provision_sandbox_module, "_installation_behind_sandbox_token", return_value=None)
    capture_exception = mocker.patch("products.tasks.backend.exceptions.capture_exception")
    warning = mocker.patch("products.tasks.backend.temporal.process_task.activities.provision_sandbox.logger.warning")

    with pytest.raises(expected_error) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox,
            CloneRepositoryInSandboxInput(
                context=context,
                sandbox_id="sandbox-id",
                repository="example/repo",
                github_token=token,
                shallow_clone=True,
            ),
        )

    assert warning.call_args.args == ("repository_clone_failed",)
    diagnostic = warning.call_args.kwargs["extra"]
    for key in ("stdout", "stderr", "error"):
        assert diagnostic[key] == error.value.context[key]
        assert len(error.value.context[key]) <= 500
    assert diagnostic["run_id"] == "run-id"
    assert diagnostic["shallow_clone"] is True
    assert diagnostic["has_github_token"] is True
    assert error.value.context["stdout"] == "x" * 490 + "<redacted>"
    assert error.value.context["stderr"] == (
        f"{failure} https://x-access-token:<redacted>@github.com/example/repo.git/"
    )
    assert error.value.context["error"].startswith("https://x-access-token:<redacted>@github.com/example/repo.git/ ")
    diagnostics = str(error.value.details) + str(capture_exception.call_args_list) + str(diagnostic)
    assert token not in diagnostics
    assert "fake-other-credential" not in diagnostics


def _clone_context(**overrides) -> TaskProcessingContext:
    fields = {
        "task_id": "f4a8f636-e941-4f2e-8dbc-1c7637205cdb",
        "run_id": "run-id",
        "team_id": 1,
        "team_uuid": "team-uuid",
        "organization_id": "organization-id",
        "github_integration_id": 123,
        "repository": "acme/repo",
        "distinct_id": "distinct-id",
        "state": {},
    }
    return TaskProcessingContext(**{**fields, **overrides})


def _clone_input(context: TaskProcessingContext, github_token: str) -> CloneRepositoryInSandboxInput:
    return CloneRepositoryInSandboxInput(
        context=context,
        sandbox_id="sandbox-id",
        repository="acme/repo",
        github_token=github_token,
        shallow_clone=True,
    )


def _mock_clone_sandbox(mocker, clone_result: ExecutionResult):
    sandbox = mocker.Mock()
    sandbox.clone_repository.return_value = clone_result
    mocker.patch.object(
        provision_sandbox_module,
        "get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=mocker.Mock(return_value=sandbox)),
    )
    return sandbox


@pytest.mark.parametrize(
    "installation_unavailable, expected_error",
    [(True, RepositoryAccessError), (False, RepositoryCloneError)],
    ids=["installation_unavailable", "installation_state_unknown"],
)
def test_denied_clone_is_permanent_only_when_installation_is_marked_unavailable(
    mocker, activity_environment, installation_unavailable, expected_error
):
    stderr = (
        "Cloning into 'repo'...\n"
        "warning: redirecting to https://x-access-token:ghs_secret@github.com/acme/repo.git/\n"
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n"
    )
    _mock_clone_sandbox(mocker, ExecutionResult(stdout="", stderr=stderr, exit_code=128, error=None))
    installation = mocker.Mock()
    installation.installation_unavailable.return_value = installation_unavailable
    mocker.patch.object(provision_sandbox_module, "_installation_behind_sandbox_token", return_value=installation)
    forget = mocker.patch.object(provision_sandbox_module, "forget_cached_github_tokens")
    mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(expected_error) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox, _clone_input(_clone_context(), github_token="ghs_secret")
        )

    assert error.value.non_retryable is installation_unavailable
    assert error.value.context["stderr"] == stderr.replace("ghs_secret", "<redacted>")
    assert "ghs_secret" not in str(error.value)
    installation.installation_unavailable.assert_called_once_with()
    if installation_unavailable:
        forget.assert_not_called()
    else:
        forget.assert_called_once_with(installation, ["acme/repo"])
        assert error.value.next_retry_delay == timedelta(seconds=1)


@pytest.mark.parametrize("github_token", ["", "ghu_user"], ids=["no_token", "unresolved_installation"])
def test_denied_clone_without_resolved_installation_remains_retryable(mocker, activity_environment, github_token):
    _mock_clone_sandbox(
        mocker,
        ExecutionResult(
            stdout="",
            stderr="fatal: Authentication failed for 'https://github.com/acme/repo.git/'\n",
            exit_code=128,
            error=None,
        ),
    )
    installation = mocker.patch.object(
        provision_sandbox_module, "_installation_behind_sandbox_token", return_value=None
    )

    with pytest.raises(RepositoryCloneError) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox, _clone_input(_clone_context(), github_token=github_token)
        )

    assert error.value.non_retryable is False
    assert error.value.next_retry_delay == timedelta(seconds=1)
    assert installation.called is bool(github_token)


def test_egress_capacity_refusal_backs_off_instead_of_burning_clone_retries(mocker, activity_environment):
    _mock_clone_sandbox(
        mocker,
        ExecutionResult(
            stdout="",
            stderr=(
                "fatal: unable to access "
                "'http://egress-relay-0123456789abcdef0123456789abcdef:8080/v1/git/acme/repo.git/': "
                "The requested URL returned error: 429\n"
            ),
            exit_code=128,
            error=None,
        ),
    )
    mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(RepositoryCloneError) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox, _clone_input(_clone_context(), github_token="")
        )

    assert error.value.next_retry_delay == timedelta(
        seconds=provision_sandbox_module.EGRESS_CAPACITY_RETRY_DELAYS_SECONDS[0]
    )


@pytest.mark.parametrize(
    "integrations, expected_error",
    [
        ([True], RepositoryAccessError),
        ([True, False], RepositoryCloneError),
    ],
    ids=["unavailable_team_installation", "available_team_installation_wins"],
)
def test_denial_classification_resolves_team_installation_state(
    mocker, activity_environment, integrations, expected_error
):
    rows = []
    for index, unavailable in enumerate(integrations):
        row = mocker.Mock(spec=Integration)
        row.kind = "github"
        config: dict[str, object] = {"account": {"type": "Organization", "name": str(index + 1)}}
        if unavailable:
            config[INSTALLATION_UNAVAILABLE_SINCE_CONFIG_KEY] = "2026-01-01T00:00:00Z"
        row.config = config
        row.auth_type = "oauth"
        row.errors = ""
        row.integration_id = str(index + 1)
        rows.append(row)
    mocker.patch("posthog.integrations.IntegrationManager.github.oauth.list", return_value=rows)
    # The adapter reads the repository list through the SDK, not from the row.
    mocker.patch(
        "posthog.integrations.accessors.AuthAccessor.get_repository_cache",
        return_value=RepositoryCache(repositories=None, updated_at=None),
    )
    mocker.patch.object(provision_sandbox_module, "forget_cached_github_tokens")
    context = _clone_context(state={"github_read_access": True})
    stderr = "fatal: Authentication failed for 'https://github.com/acme/repo.git/'\n"
    _mock_clone_sandbox(mocker, ExecutionResult(stdout="", stderr=stderr, exit_code=128, error=None))
    mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(expected_error) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox,
            _clone_input(context, github_token="github-token"),
        )

    assert error.value.non_retryable is (expected_error is RepositoryAccessError)


@pytest.mark.parametrize(
    "stderr, api_status",
    [
        ("fatal: could not read Username for 'https://github.com': terminal prompts disabled\n", 403),
        ("fatal: Authentication failed for 'https://github.com/acme/repo.git/'\n", 404),
    ],
    ids=["username_prompt_denial", "stale_installation_token"],
)
def test_denied_clone_retries_with_a_refreshed_token(mocker, activity_environment, stderr, api_status):
    activity_environment.info = dataclasses.replace(activity_environment.info, attempt=1)
    sandbox = _mock_clone_sandbox(mocker, ExecutionResult(stdout="", stderr="", exit_code=0))
    sandbox.clone_repository.side_effect = [
        ExecutionResult(stdout="", stderr=stderr, exit_code=128, error=None),
        ExecutionResult(stdout="", stderr="", exit_code=0),
    ]
    installation = mocker.Mock()
    installation.installation_unavailable.return_value = False
    installation.api_request.return_value.status_code = api_status
    mocker.patch.object(provision_sandbox_module, "_installation_behind_sandbox_token", return_value=installation)
    forget = mocker.patch.object(provision_sandbox_module, "forget_cached_github_tokens")
    mocker.patch.object(provision_sandbox_module, "_reresolve_sandbox_github_token", return_value="fresh-token")
    mocker.patch.object(provision_sandbox_module, "_prepare_posthog_desktop_cloud_task")
    mocker.patch.object(provision_sandbox_module, "sandbox_credential_lock", return_value=nullcontext(True))
    apply_credentials = mocker.patch.object(
        provision_sandbox_module, "apply_github_credentials_to_sandbox", return_value=True
    )
    mocker.patch("products.tasks.backend.exceptions.capture_exception")
    clone_input = _clone_input(_clone_context(), github_token="github-token")

    with pytest.raises(RepositoryCloneError) as error:
        async_to_sync(activity_environment.run)(clone_repository_in_sandbox, clone_input)

    assert error.value.non_retryable is False
    assert error.value.next_retry_delay == timedelta(seconds=1)
    forget.assert_called_once_with(installation, ["acme/repo"])
    installation.api_request.assert_not_called()

    activity_environment.info = dataclasses.replace(activity_environment.info, attempt=2)
    async_to_sync(activity_environment.run)(clone_repository_in_sandbox, clone_input)

    assert [call.kwargs["github_token"] for call in sandbox.clone_repository.call_args_list] == [
        "github-token",
        "fresh-token",
    ]
    apply_credentials.assert_called_once_with(sandbox, ["acme/repo"], "fresh-token")


@pytest.mark.parametrize(
    "attempt, input_token, fresh_token, lock_acquired, expected_token, credentials_applied",
    [
        (1, "github-token", "fresh-token", True, "github-token", False),
        (2, "github-token", "fresh-token", True, "fresh-token", True),
        (2, "github-token", "fresh-token", False, "fresh-token", False),
        (2, "", "", True, "", False),
        (2, "", "fresh-token", True, "fresh-token", True),
    ],
    ids=[
        "first_attempt",
        "retry",
        "retry_without_credential_lock",
        "anonymous_public_retry",
        "anonymous_retry_with_new_token",
    ],
)
def test_retried_clone_resolves_a_fresh_github_token(
    mocker, activity_environment, attempt, input_token, fresh_token, lock_acquired, expected_token, credentials_applied
):
    activity_environment.info = dataclasses.replace(activity_environment.info, attempt=attempt)
    sandbox = _mock_clone_sandbox(mocker, ExecutionResult(stdout="", stderr="", exit_code=0))
    reresolve = mocker.patch.object(
        provision_sandbox_module, "_reresolve_sandbox_github_token", return_value=fresh_token
    )
    mocker.patch.object(provision_sandbox_module, "_prepare_posthog_desktop_cloud_task")
    mocker.patch.object(provision_sandbox_module, "sandbox_credential_lock", return_value=nullcontext(lock_acquired))
    apply_credentials = mocker.patch.object(
        provision_sandbox_module, "apply_github_credentials_to_sandbox", return_value=True
    )

    async_to_sync(activity_environment.run)(
        clone_repository_in_sandbox, _clone_input(_clone_context(), github_token=input_token)
    )

    assert sandbox.clone_repository.call_args.kwargs["github_token"] == expected_token
    assert reresolve.called is (attempt > 1)
    if credentials_applied:
        apply_credentials.assert_called_once_with(sandbox, ["acme/repo"], "fresh-token")
    else:
        apply_credentials.assert_not_called()


def test_retried_clone_fails_transiently_when_no_fresh_token_is_available(mocker, activity_environment):
    activity_environment.info = dataclasses.replace(activity_environment.info, attempt=2)
    sandbox = _mock_clone_sandbox(mocker, ExecutionResult(stdout="", stderr="", exit_code=0))
    mocker.patch.object(provision_sandbox_module, "_reresolve_sandbox_github_token", return_value="")
    mocker.patch("products.tasks.backend.exceptions.capture_exception")

    with pytest.raises(RepositoryCloneError) as error:
        async_to_sync(activity_environment.run)(
            clone_repository_in_sandbox, _clone_input(_clone_context(), github_token="github-token")
        )

    assert error.value.non_retryable is False
    sandbox.clone_repository.assert_not_called()


@pytest.mark.parametrize(
    "state, github_integration_id, authorship_mode, expected",
    [
        ({"github_read_access": True}, None, None, "readonly"),
        ({}, 123, PrAuthorshipMode.BOT, "installation"),
        ({}, 123, PrAuthorshipMode.USER, None),
        ({}, None, PrAuthorshipMode.BOT, None),
    ],
    ids=["readonly_run", "bot_run_with_installation", "user_authored_run", "run_without_integration"],
)
def test_installation_behind_sandbox_token_skips_user_credentials(
    mocker, state, github_integration_id, authorship_mode, expected
):
    mocker.patch.object(provision_sandbox_module, "_load_task")
    mocker.patch.object(provision_sandbox_module, "get_pr_authorship_mode", return_value=authorship_mode)
    mocker.patch.object(provision_sandbox_module, "resolve_readonly_github_integration", return_value="readonly")
    mocker.patch.object(
        provision_sandbox_module, "resolve_installation_github_integration", return_value="installation"
    )

    context = _clone_context(state=state, github_integration_id=github_integration_id)

    assert provision_sandbox_module._installation_behind_sandbox_token(context) == expected


def _prepared_for_create() -> PrepareSandboxForRepositoryOutput:
    return PrepareSandboxForRepositoryOutput(
        sandbox_name="sandbox-name",
        repository="posthog/posthog",
        github_token="github-token",
        branch=None,
        environment_variables={},
        snapshot_id=None,
        snapshot_external_id=None,
        used_snapshot=False,
        should_create_snapshot=False,
        shallow_clone=True,
        image_source="fresh",
        image_source_label="fresh image",
    )


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize(
    "state, reason",
    [
        ((True, True), "organization_pending_deletion"),
        ((True, False), "organization_pending_deletion"),
        ((False, False), "organization_deactivated"),
        (None, "organization_not_found"),
    ],
)
def test_blocked_organization_creates_no_sandbox(
    mocker, activity_environment, organization_state, warm, state, reason
) -> None:
    organization_state.return_value = state
    context = _context_for_desktop_bootstrap()
    context.state = {"await_user_message": warm}
    sandbox_class = mocker.patch.object(provision_sandbox_module, "get_sandbox_class_for_run_backend")

    error_type = ComputeBillingLimitError if reason == "organization_deactivated" else OrganizationExecutionError
    with pytest.raises(error_type) as error:
        async_to_sync(activity_environment.run)(
            create_sandbox_for_repository,
            CreateSandboxForRepositoryInput(context=context, prepared=_prepared_for_create()),
        )

    assert error.value.non_retryable is True
    assert error.value.type == error_type.__name__
    assert error.value.context["reason"] == reason
    sandbox_class.return_value.create.assert_not_called()


@pytest.mark.parametrize("warm", [False, True])
def test_active_session_cap_refuses_a_cold_start_before_create(mocker, warm: bool) -> None:
    context = _context_for_desktop_bootstrap()
    context.state = {"await_user_message": warm}
    task = mocker.Mock(
        origin_product=Task.OriginProduct.USER_CREATED, created_by_id=7, signal_report_id=None, id="task-id"
    )
    task.team.organization_id = "organization-id"
    mocker.patch.object(provision_sandbox_module, "_load_task", return_value=task)
    mocker.patch.object(provision_sandbox_module, "get_compute_quota_denial_reason", return_value=None)
    cap_hit = mocker.patch.object(SandboxWarmer, "active_session_cap_hit", return_value="user")
    mocker.patch.object(provision_sandbox_module, "_emit_image_source_log")
    mocker.patch.object(provision_sandbox_module, "_apply_modal_network_policy")
    mocker.patch.object(provision_sandbox_module, "_build_sandbox_tags", return_value={})
    create = mocker.Mock(side_effect=RuntimeError("created"))
    mocker.patch.object(
        provision_sandbox_module, "get_sandbox_class_for_run_backend", return_value=mocker.Mock(create=create)
    )

    with pytest.raises(RuntimeError if warm else ActiveSessionCapError) as error:
        async_to_sync(provision_sandbox_module._create_sandbox_for_repository)(
            CreateSandboxForRepositoryInput(context=context, prepared=_prepared_for_create())
        )

    if warm:
        cap_hit.assert_not_called()
        create.assert_called_once()
    else:
        assert isinstance(error.value, ActiveSessionCapError)
        assert error.value.non_retryable is True
        assert error.value.message == SandboxWarmer.active_session_cap_detail(Task.OriginProduct.USER_CREATED, "user")
        cap_hit.assert_called_once_with(
            Task.OriginProduct.USER_CREATED,
            organization_id="organization-id",
            created_by_id=7,
            exclude_run_id="run-id",
            signal_report_id=None,
            task_id="task-id",
        )
        create.assert_not_called()


@pytest.mark.parametrize(
    "failing_step,destroy_fails,agent_version_persisted",
    [
        ("get_connect_credentials", False, False),
        ("get_connect_credentials", True, False),
        ("run_post_create_housekeeping", False, False),
        ("persist_sandbox_connection", False, True),
    ],
)
def test_a_failure_after_create_destroys_the_fresh_sandbox(
    mocker, failing_step: str, destroy_fails: bool, agent_version_persisted: bool
):
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        state={"await_user_message": True},
    )
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.image_fallback = None
    sandbox.config.snapshot_restored = False
    sandbox.launch_dev_stack_bootstrap.return_value = False
    sandbox.run_post_create_housekeeping.return_value = _housekeeping("1.2.3")
    failure: Exception = SandboxRateLimitedError(
        "Sandbox control plane is rate limited", {"sandbox_id": "sandbox-id", "operation": "create_connect_token"}
    )
    if failing_step == "persist_sandbox_connection":
        failure = ActiveSessionCapError({"run_id": "run-id"}, "org", "Your organization is at its cap.")
        mocker.patch.object(provision_sandbox_module, "persist_sandbox_connection", side_effect=failure)
    else:
        getattr(sandbox, failing_step).side_effect = failure
    if destroy_fails:
        sandbox.destroy.side_effect = SandboxCleanupError(
            "Failed to destroy sandbox", {"sandbox_id": "sandbox-id"}, cause=RuntimeError("terminate failed")
        )

    mocker.patch.object(
        provision_sandbox_module,
        "get_sandbox_class_for_run_backend",
        return_value=mocker.Mock(create=mocker.Mock(return_value=sandbox)),
    )
    mocker.patch.object(provision_sandbox_module, "emit_agent_log")
    mocker.patch.object(provision_sandbox_module, "_emit_image_source_log")
    mocker.patch.object(provision_sandbox_module, "_apply_modal_network_policy")
    mocker.patch.object(provision_sandbox_module, "_build_sandbox_tags", return_value={})
    mocker.patch.object(provision_sandbox_module, "record_sandbox_created")
    mocker.patch.object(provision_sandbox_module, "increment_snapshot_usage")
    mocker.patch.object(provision_sandbox_module, "increment_snapshot_restore")
    task_run = mocker.patch.object(provision_sandbox_module, "TaskRun")
    mocker.patch.object(provision_sandbox_module, "pinned_agent_version", return_value="1.2.3")

    with pytest.raises(type(failure)):
        async_to_sync(provision_sandbox_module._create_sandbox_for_repository)(
            CreateSandboxForRepositoryInput(context=context, prepared=_prepared_for_create())
        )

    sandbox.destroy.assert_called_once_with()
    expected_state_writes = (
        [mocker.call("run-id", updates={"agent_version": "1.2.3", "agent_version_expected": "1.2.3"}, remove_keys=[])]
        if agent_version_persisted
        else []
    )
    assert task_run.update_state_atomic.call_args_list == expected_state_writes
    task_run.clear_sandbox_connection_state_atomic.assert_called_once_with("run-id", "sandbox-id")


def _housekeeping(agent_version: str | None) -> SandboxHousekeeping:
    return SandboxHousekeeping(
        agent_version=agent_version,
        cpu_billing_sampler_started=True,
        cpu_usage_usec=None,
        billed_cpu_usage_usec=None,
        cpu_usage_measured_at=None,
    )


def _create_and_record_agent_version(
    mocker,
    agent_version: str | None,
    pinned: str | None,
    *,
    context: TaskProcessingContext | None = None,
    prepared: PrepareSandboxForRepositoryOutput | None = None,
    snapshot_restored: bool = False,
    extra_state: dict[str, str] | None = None,
    image_fallback: str | None = None,
) -> tuple[MagicMock, list[dict[str, str]], CreateSandboxForRepositoryOutput]:
    context = context or _context_for_desktop_bootstrap()
    context.state = {"await_user_message": True, **(extra_state or {})}
    sandbox = mocker.Mock(id="sandbox-id")
    sandbox.config.image_fallback = image_fallback
    sandbox.config.snapshot_restored = snapshot_restored
    sandbox.config.ttl_seconds = 60
    sandbox.launch_dev_stack_bootstrap.return_value = False
    sandbox.run_post_create_housekeeping.return_value = _housekeeping(agent_version)
    mocker.patch.object(
        provision_sandbox_module,
        "get_sandbox_class_for_run_backend",
        return_value=mocker.Mock(create=mocker.Mock(return_value=sandbox)),
    )
    for name in (
        "emit_agent_log",
        "_emit_image_source_log",
        "_apply_modal_network_policy",
        "record_sandbox_created",
        "increment_snapshot_usage",
        "increment_snapshot_restore",
        "persist_sandbox_connection",
    ):
        mocker.patch.object(provision_sandbox_module, name)
    mocker.patch.object(provision_sandbox_module, "_build_sandbox_tags", return_value={})
    mocker.patch.object(provision_sandbox_module, "pinned_agent_version", return_value=pinned)
    update_state = mocker.patch.object(provision_sandbox_module.TaskRun, "update_state_atomic")
    warning = mocker.spy(provision_sandbox_module.logger, "warning")

    result = async_to_sync(provision_sandbox_module._create_sandbox_for_repository)(
        CreateSandboxForRepositoryInput(context=context, prepared=prepared or _prepared_for_create())
    )

    assert result.sandbox_id == "sandbox-id"
    mismatch_extras = [
        call.kwargs["extra"]
        for call in warning.call_args_list
        if call.args[0] == "Sandbox agent version differs from the pinned version"
    ]
    return update_state, mismatch_extras, result


@pytest.mark.parametrize(
    ("agent_version", "pinned", "updates", "remove_keys", "warns"),
    [
        ("1.2.3", "1.2.3", {"agent_version": "1.2.3", "agent_version_expected": "1.2.3"}, [], False),
        ("1.2.3", "1.2.4", {"agent_version": "1.2.3", "agent_version_expected": "1.2.4"}, [], True),
        ("1.2.3", None, {"agent_version": "1.2.3"}, ["agent_version_expected"], False),
        (None, "1.2.4", {"agent_version_expected": "1.2.4"}, ["agent_version"], False),
        (None, None, {}, ["agent_version", "agent_version_expected"], False),
    ],
)
def test_create_sandbox_records_installed_agent_version(
    mocker,
    agent_version: str | None,
    pinned: str | None,
    updates: dict[str, str],
    remove_keys: list[str],
    warns: bool,
) -> None:
    update_state, mismatch_extras, _ = _create_and_record_agent_version(mocker, agent_version, pinned)

    update_state.assert_called_once_with("run-id", updates=updates, remove_keys=remove_keys)
    expected_extras = (
        [{"run_id": "run-id", "sandbox_id": "sandbox-id", "agent_version": "1.2.3", "agent_version_expected": "1.2.4"}]
        if warns
        else []
    )
    assert mismatch_extras == expected_extras


@pytest.mark.parametrize(
    ("source", "compared"),
    [
        ("hogland_golden", False),
        ("custom_vm_image", False),
        ("repository_snapshot", False),
        ("directory_snapshot", True),
    ],
)
def test_create_sandbox_compares_the_agent_with_the_pin_only_for_pinned_images(
    mocker, source: str, compared: bool
) -> None:
    context = _context_for_desktop_bootstrap(image_name="custom-image" if source == "custom_vm_image" else None)
    context.sandbox_backend = "hogland" if source == "hogland_golden" else "modal"
    context.use_modal_vm_sandbox = source == "custom_vm_image"
    prepared = _prepared_for_create()
    restored = source.endswith("_snapshot")
    if restored:
        prepared = dataclasses.replace(
            prepared,
            snapshot_id="snapshot-id" if source == "repository_snapshot" else None,
            snapshot_external_id="snapshot-id" if source == "directory_snapshot" else None,
            used_snapshot=True,
        )

    update_state, mismatch_extras, _ = _create_and_record_agent_version(
        mocker, "1.2.3", "1.2.4", context=context, prepared=prepared, snapshot_restored=restored
    )

    if compared:
        update_state.assert_called_once_with(
            "run-id", updates={"agent_version": "1.2.3", "agent_version_expected": "1.2.4"}, remove_keys=[]
        )
        assert len(mismatch_extras) == 1
    else:
        update_state.assert_called_once_with(
            "run-id", updates={"agent_version": "1.2.3"}, remove_keys=["agent_version_expected"]
        )
        assert mismatch_extras == []


@pytest.mark.parametrize(
    ("extra_state", "image_fallback", "expected_reason"),
    [
        ({"custom_image_id": "image-id"}, None, None),
        ({"custom_image_id": "image-id"}, "custom image custom:latest unavailable -> base image", "boot_failed"),
        (
            {"custom_image_id": "image-id"},
            "custom image custom:latest with local package overlay -> custom image custom:latest",
            None,
        ),
        ({}, "custom image custom:latest unavailable -> base image", None),
    ],
    ids=["custom_image_booted", "base_image_booted", "overlay_dropped", "environment_image_fell_back"],
)
def test_create_records_a_per_run_custom_image_boot_fallback(
    mocker, extra_state: dict[str, str], image_fallback: str | None, expected_reason: str | None
) -> None:
    context = _context_for_desktop_bootstrap(image_name="custom:latest")
    context.use_modal_vm_sandbox = True

    update_state, _, result = _create_and_record_agent_version(
        mocker, "1.2.3", "1.2.3", context=context, extra_state=extra_state, image_fallback=image_fallback
    )

    reason_writes = [
        call.kwargs["updates"]
        for call in update_state.call_args_list
        if CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY in call.kwargs.get("updates", {})
    ]
    assert reason_writes == ([{CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY: expected_reason}] if expected_reason else [])
    assert result.custom_image_fallback_reason == expected_reason


@pytest.mark.parametrize(
    "mode", ["disabled", "observation", "enrollment", "resume", "bounded_resume", "unselected_resume"]
)
def test_create_reads_sandbox_launch_options_from_the_run_context(mocker, mode: str):
    # The prepare output carries no template on purpose: a prepare activity claimed by an
    # older worker during a rolling deploy returns the old shape.
    observe = mode != "disabled"
    resume = mode.endswith("resume")
    context = TaskProcessingContext(
        task_id="task-id",
        run_id="run-id",
        team_id=1,
        team_uuid="team-uuid",
        organization_id="organization-id",
        github_integration_id=123,
        repository="posthog/posthog",
        distinct_id="distinct-id",
        state={"await_user_message": True, "sandbox_template": "default_base" if observe else "autoresearch_base"},
        use_modal_vm_sandbox=observe,
        agent_egress_observation_config="/run/egress/observation.json" if observe else None,
        agent_egress_enrollment_enabled=mode in ("enrollment", "resume"),
        agent_egress_maintain_for_run=mode in ("enrollment", "resume", "unselected_resume"),
    )
    prepared = _prepared_for_create()
    if resume:
        context.state = {
            **(context.state or {}),
            "same_run_resume": True,
            "snapshot_kind": RESUME_SNAPSHOT_KIND,
            "snapshot_external_id": "im-example",
            "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
        }
        prepared = dataclasses.replace(
            prepared,
            snapshot_external_id="im-example",
            snapshot_mount_path=DEFAULT_SANDBOX_WORKING_DIR,
            snapshot_source="resume",
            used_snapshot=True,
        )
    create = mocker.Mock(
        side_effect=SandboxRateLimitedError("Sandbox control plane is rate limited", {"operation": "create"})
    )
    mocker.patch.object(
        provision_sandbox_module, "get_sandbox_class_for_run_backend", return_value=mocker.Mock(create=create)
    )
    mocker.patch.object(provision_sandbox_module, "emit_agent_log")
    mocker.patch.object(provision_sandbox_module, "_emit_image_source_log")
    mocker.patch.object(provision_sandbox_module, "_apply_modal_network_policy")
    mocker.patch.object(provision_sandbox_module, "_build_sandbox_tags", return_value={})

    rejected = mode in ("bounded_resume", "unselected_resume")
    with pytest.raises(ValueError if rejected else SandboxRateLimitedError):
        async_to_sync(provision_sandbox_module._create_sandbox_for_repository)(
            CreateSandboxForRepositoryInput(context=context, prepared=prepared)
        )

    if rejected:
        create.assert_not_called()
        return
    config = create.call_args.args[0]
    assert config.template == (SandboxTemplate.VM_BASE if observe else SandboxTemplate.AUTORESEARCH_BASE)
    assert config.agent_egress_observation is observe
    assert config.agent_egress_resume is resume
    assert config.resume_snapshot_external_id == ("im-example" if resume else None)
    assert config.snapshot_mount_path == (DEFAULT_SANDBOX_WORKING_DIR if resume else None)
    assert config.outbound_domain_allowlist is None
    assert config.block_network is False
