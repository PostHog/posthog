from __future__ import annotations

import os
import re
import shlex
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from products.tasks.backend.exceptions import (
    ProcessTaskError,
    ProcessTaskFatalError,
    SandboxExecutionError,
    SandboxProvisionError,
)
from products.tasks.backend.logic.services import sandbox as sandbox_module
from products.tasks.backend.logic.services.agent_server_launcher import (
    AGENT_SERVER_LAUNCH_CAPABILITIES,
    AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX,
    AGENT_SERVER_PREFLIGHT_REUSE_MARKER,
    AgentServerPreflight,
)
from products.tasks.backend.logic.services.docker_sandbox import (
    DockerSandbox,
    _base_dockerfile_path,
    _pinned_agent_version,
)
from products.tasks.backend.logic.services.local_skills import (
    ENV_DISABLE_BUNDLED_SKILLS,
    ENV_EVAL_SKILLS_MANIFEST,
    ENV_LOCAL_SKILLS_HOST_PATH,
)
from products.tasks.backend.logic.services.sandbox import (
    ExecutionResult,
    SandboxConfig,
    SandboxStatus,
    SandboxTemplate,
    get_sandbox_class,
    get_sandbox_class_for_backend,
    parse_sandbox_repo_mount_map,
    pinned_agent_version,
    redact_sandbox_command,
)

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings


def _agent_server_launch_command(mock_execute: Any) -> str:
    """Return the agent-server launch command among the execute calls.

    start_agent_server writes the BASH_ENV script (extra execute calls) before
    launching the server, so the launch is no longer the first execute call.
    """
    for call in mock_execute.call_args_list:
        command = call.args[0]
        if "./node_modules/.bin/agent-server" in command:
            return command
    raise AssertionError("agent-server launch command not found among execute calls")


def _preflight_stdout(capabilities: tuple[str, ...] = AGENT_SERVER_LAUNCH_CAPABILITIES) -> str:
    return "\n".join(f"{AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX}{capability}" for capability in capabilities)


def docker_available() -> bool:
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=5)
        return result.returncode == 0
    except Exception:
        return False


def is_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") is not None or os.environ.get("CI") is not None


class TestSandboxProviderGuard:
    """The docker/modal_docker provider guards run at module import time. They must block
    production (neither DEBUG nor TEST) but never trip test collection, where settings load
    with DEBUG off but TEST on. No Docker daemon needed, so this runs in CI unlike the classes below."""

    @parameterized.expand(
        [
            ("docker_production_blocked", "docker", False, False, True),
            ("docker_local_dev_debug", "docker", True, False, False),
            ("docker_test_context", "docker", False, True, False),
            # MODAL_DOCKER blocked in production — the guard fires before the modal import.
            ("modal_docker_production_blocked", "MODAL_DOCKER", False, False, True),
            ("modal_evals_production_blocked", "MODAL_EVALS", False, False, True),
        ]
    )
    @patch("products.tasks.backend.logic.services.sandbox.settings")
    def test_provider_guard(self, _name, provider, debug, test, expect_raise, mock_settings):
        mock_settings.SANDBOX_PROVIDER = provider
        mock_settings.DEBUG = debug
        mock_settings.TEST = test

        if expect_raise:
            with pytest.raises(RuntimeError, match="for local development only"):
                get_sandbox_class()
        else:
            assert get_sandbox_class() is DockerSandbox

    @parameterized.expand(
        [
            ("MODAL_DOCKER", "posthog-sandbox-modal-docker-default", "posthog-sandbox-modal-docker-self-driving"),
            ("MODAL_EVALS", "posthog-sandbox-evals", "posthog-sandbox-evals"),
        ]
    )
    @patch("products.tasks.backend.logic.services.sandbox.settings")
    def test_modal_local_build_provider(self, provider, default_app, self_driving_app, mock_settings):
        mock_settings.SANDBOX_PROVIDER = provider
        mock_settings.DEBUG = False
        mock_settings.TEST = True

        for sandbox_class in (
            get_sandbox_class(),
            get_sandbox_class_for_backend(provider.lower()),
            get_sandbox_class_for_backend(provider),
        ):
            assert getattr(sandbox_class, "DEFAULT_APP_NAME", None) == default_app
            assert getattr(sandbox_class, "SELF_DRIVING_APP_NAME", None) == self_driving_app
            assert sandbox_class.creation_timeout_seconds == 30 * 60


@pytest.mark.skipif(is_ci() or not docker_available(), reason="Docker sandbox tests only run locally, not in CI")
class TestSandboxFactory:
    """Tests for sandbox factory and production safety."""

    @patch("products.tasks.backend.logic.services.sandbox.settings")
    def test_modal_sandbox_default_in_debug(self, mock_settings):
        mock_settings.SANDBOX_PROVIDER = None
        mock_settings.DEBUG = True

        from products.tasks.backend.logic.services.modal_sandbox import ModalSandbox

        sandbox_class = get_sandbox_class()
        assert sandbox_class == ModalSandbox

    @patch("products.tasks.backend.logic.services.sandbox.settings")
    def test_modal_sandbox_default_in_production(self, mock_settings):
        mock_settings.SANDBOX_PROVIDER = None
        mock_settings.DEBUG = False

        from products.tasks.backend.logic.services.modal_sandbox import ModalSandbox

        sandbox_class = get_sandbox_class()
        assert sandbox_class == ModalSandbox


class TestDockerSandboxUnit:
    @pytest.mark.parametrize(
        "source,debug,template,expected",
        [
            ("local", True, SandboxTemplate.DEFAULT_BASE, "local"),
            ("production", True, SandboxTemplate.DEFAULT_BASE, "production"),
            ("local", False, SandboxTemplate.DEFAULT_BASE, None),
            ("local", True, SandboxTemplate.SLIM_BASE, None),
        ],
    )
    def test_create_installs_fixed_skills_only_for_development_tasks(
        self, settings: Settings, source: str, debug: bool, template: SandboxTemplate, expected: str | None
    ) -> None:
        settings.DEBUG = debug
        with (
            patch.dict(os.environ, {"POSTHOG_DESKTOP_SKILLS": source}),
            patch.object(DockerSandbox, "_get_image", return_value="test-image"),
            patch.object(DockerSandbox, "_run", return_value=MagicMock(stdout="test-container", returncode=0)) as run,
            patch("products.tasks.backend.logic.services.docker_sandbox.snapshot_local_task_skills") as snapshot,
            patch.object(DockerSandbox, "_install_local_skills") as install,
        ):
            DockerSandbox.create(SandboxConfig(name="test-skills", template=template))
        if expected == "local":
            snapshot.assert_called_once()
            snapshot_dir = snapshot.call_args.args[0]
            install.assert_called_once_with(snapshot_dir)
            assert not snapshot_dir.exists()
        else:
            snapshot.assert_not_called()
            if expected == "production":
                install.assert_called_once_with(None)
            else:
                install.assert_not_called()
        assert any(call.args[0][:2] == ["docker", "run"] for call in run.call_args_list)

    @pytest.mark.parametrize("failure_stage", ["build", "install"])
    def test_create_stops_on_local_skill_failure(self, settings: Settings, failure_stage: str) -> None:
        settings.DEBUG = True
        with (
            patch.dict(os.environ, {"POSTHOG_DESKTOP_SKILLS": "local"}),
            patch.object(DockerSandbox, "_get_image", return_value="test-image"),
            patch.object(DockerSandbox, "_run", return_value=MagicMock(stdout="test-container", returncode=0)) as run,
            patch("products.tasks.backend.logic.services.docker_sandbox.snapshot_local_task_skills") as snapshot,
            patch.object(DockerSandbox, "_install_local_skills") as install,
            patch.object(DockerSandbox, "destroy") as destroy,
        ):
            failing_step = snapshot if failure_stage == "build" else install
            failing_step.side_effect = RuntimeError("skill failure")
            with pytest.raises(ProcessTaskError, match="local task skills") as error:
                DockerSandbox.create(SandboxConfig(name="test-skills"))
        assert error.value.context["error"] == "skill failure"
        assert not snapshot.call_args.args[0].exists()
        if failure_stage == "build":
            assert error.value.non_retryable
            assert not any(call.args[0][:2] == ["docker", "run"] for call in run.call_args_list)
            install.assert_not_called()
            destroy.assert_not_called()
        else:
            destroy.assert_called_once()

    """Unit tests that don't require Docker."""

    @pytest.mark.parametrize(
        "command",
        [
            "env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=secret-token ./node_modules/.bin/agent-server",
            "bash -c 'env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=secret-token ./node_modules/.bin/agent-server'",
            "env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN='secret token' ./node_modules/.bin/agent-server",
        ],
    )
    def test_redact_sandbox_command_hides_event_ingest_token(self, command):
        redacted = redact_sandbox_command(command)

        assert "secret-token" not in redacted
        assert "secret token" not in redacted
        assert "POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=<redacted>" in redacted

    def test_redact_sandbox_command_hides_mcp_credentials(self) -> None:
        command = 'agent-server --mcpServers \'[{"headers":{"Authorization":"Bearer secret-token"}}]\' --port 8080'

        redacted = redact_sandbox_command(command)

        assert redacted == "agent-server --mcpServers <redacted> --port 8080"

    @pytest.mark.parametrize(
        "command",
        [
            "base64 -d > /tmp/value <<'POSTHOG_FILE_EOF'\nc2VjcmV0\nPOSTHOG_FILE_EOF",
            "base64 -d >> /tmp/value.tmp <<'POSTHOG_FILE_EOF' && mv /tmp/value.tmp /tmp/value\nc2VjcmV0\nPOSTHOG_FILE_EOF",
            "python3 - <<'EOF_SANDBOX_WRITE' && mv /tmp/value.tmp /tmp/value\npayload = base64.b64decode('c2VjcmV0')\nEOF_SANDBOX_WRITE",
        ],
    )
    def test_redact_sandbox_command_hides_file_heredoc(self, command: str) -> None:
        redacted = redact_sandbox_command(command)

        assert "c2VjcmV0" not in redacted
        assert "<redacted>" in redacted

    @pytest.mark.parametrize(
        "clone_url, expected",
        [
            (
                "https://x-access-token:clone-secret@github.com/PostHog/posthog.git",
                "https://x-access-token:<redacted>@github.com/PostHog/posthog.git",
            ),
            (
                "https://oauth2:clone-secret@gitlab.com/acme/platform/api.git",
                "https://oauth2:<redacted>@gitlab.com/acme/platform/api.git",
            ),
        ],
    )
    def test_redact_sandbox_command_hides_clone_token(self, clone_url: str, expected: str) -> None:
        redacted = redact_sandbox_command(f"git clone {clone_url}")

        assert "clone-secret" not in redacted
        assert expected in redacted

    @pytest.mark.parametrize("name", ("GITHUB_TOKEN", "POSTHOG_WIZARD_API_KEY"))
    def test_redact_sandbox_command_hides_worker_credentials(self, name: str) -> None:
        redacted = redact_sandbox_command(f"docker run -e {name}=worker-secret sandbox")

        assert "worker-secret" not in redacted
        assert f"{name}=<redacted>" in redacted

    @pytest.mark.parametrize(
        "input_url,expected_url",
        [
            ("http://localhost:8000", "http://host.docker.internal:8000"),
            ("http://127.0.0.1:8000", "http://host.docker.internal:8000"),
            ("https://localhost:8000/api", "https://host.docker.internal:8000/api"),
            ("https://app.posthog.com", "https://app.posthog.com"),
            ("http://localhost:8000/api/v1", "http://host.docker.internal:8000/api/v1"),
        ],
    )
    def test_transform_url_for_docker(self, input_url, expected_url):
        result = DockerSandbox._transform_url_for_docker(input_url)
        assert result == expected_url

    def test_get_local_posthog_code_root(self, tmp_path, monkeypatch):
        for file_name in (".npmrc", "package.json", "pnpm-workspace.yaml", "pnpm-lock.yaml"):
            (tmp_path / file_name).touch()
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "rimraf.mjs").touch()
        for package_name in ("agent", "harness", "agent-contracts", "git", "enricher"):
            package_path = tmp_path / "packages" / package_name
            package_path.mkdir(parents=True)
            (package_path / "package.json").touch()
        monkeypatch.setenv("LOCAL_POSTHOG_CODE_MONOREPO_ROOT", str(tmp_path))

        assert DockerSandbox._get_local_posthog_code_root() == str(tmp_path)

    def test_build_local_image_copies_minimal_workspace_into_docker_context(self, tmp_path):
        monorepo_path = tmp_path / "code"
        context_path = tmp_path / "context"
        for file_name in (".npmrc", "package.json", "pnpm-workspace.yaml", "pnpm-lock.yaml"):
            monorepo_path.mkdir(exist_ok=True)
            (monorepo_path / file_name).touch()
        (monorepo_path / "scripts").mkdir()
        (monorepo_path / "scripts" / "rimraf.mjs").touch()
        for package_name in ("agent", "harness", "agent-contracts", "git", "enricher"):
            package_path = monorepo_path / "packages" / package_name
            package_path.mkdir(parents=True)
            (package_path / "package.json").touch()

        with (
            patch.object(DockerSandbox, "_run") as run,
            patch("products.tasks.backend.logic.services.docker_sandbox.tempfile.TemporaryDirectory") as temporary,
        ):
            temporary.return_value.__enter__.return_value = str(context_path)
            DockerSandbox._build_local_image(str(monorepo_path))

        workspace_path = context_path / "local-workspace"
        assert (workspace_path / "pnpm-workspace.yaml").is_file()
        assert (workspace_path / "scripts" / "rimraf.mjs").is_file()
        assert (workspace_path / "packages" / "harness" / "package.json").is_file()
        command = run.call_args.args[0]
        assert command[0:2] == ["docker", "build"]
        assert command[-1] == str(context_path)

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    @patch("products.tasks.backend.logic.services.docker_sandbox.os.path.exists")
    def test_create_transforms_posthog_api_url(self, mock_exists, mock_run):
        mock_exists.return_value = False
        mock_run.return_value = MagicMock(stdout="abc123container", returncode=0)

        config = SandboxConfig(
            name="test-sandbox",
            template=SandboxTemplate.DEFAULT_BASE,
            environment_variables={
                "POSTHOG_API_URL": "http://localhost:8000",
                "AI_GATEWAY_URL": "http://127.0.0.1:8080",
                "POSTHOG_PROJECT_ID": "1",
            },
        )

        with patch.object(DockerSandbox, "_get_image", return_value="posthog-sandbox-base"):
            DockerSandbox.create(config)

        docker_run_call = mock_run.call_args_list[-1]
        docker_args = docker_run_call[0][0]

        env_args = " ".join(docker_args)
        assert "POSTHOG_API_URL=http://host.docker.internal:8000" in env_args
        assert "AI_GATEWAY_URL=http://host.docker.internal:8080" in env_args
        assert "POSTHOG_PROJECT_ID=1" in env_args

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    @patch("products.tasks.backend.logic.services.docker_sandbox.os.path.exists")
    def test_create_transforms_callback_url_env_vars(self, mock_exists, mock_run):
        # Streamlit sandboxes call back to PostHog via POSTHOG_SITE_URL and the
        # OTEL endpoint. Inside Docker, localhost is the container itself, so
        # these must be rewritten to host.docker.internal or introspection and
        # bridge queries fail.
        mock_exists.return_value = False
        mock_run.return_value = MagicMock(stdout="abc123container", returncode=0)

        config = SandboxConfig(
            name="test-streamlit",
            template=SandboxTemplate.STREAMLIT_BASE,
            environment_variables={
                "POSTHOG_SITE_URL": "http://localhost:8000",
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://localhost:8000/i/v1/logs",
                "POSTHOG_TEAM_ID": "1",
            },
        )

        with patch.object(DockerSandbox, "_get_image", return_value="posthog-sandbox-streamlit"):
            DockerSandbox.create(config)

        env_args = " ".join(mock_run.call_args_list[-1][0][0])
        assert "POSTHOG_SITE_URL=http://host.docker.internal:8000" in env_args
        assert "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=http://host.docker.internal:8000/i/v1/logs" in env_args
        # Non-URL env vars must pass through untouched.
        assert "POSTHOG_TEAM_ID=1" in env_args

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    def test_create_raises_clear_error_when_image_missing(self, mock_run):
        # `docker image inspect` returns non-zero when the local-only sandbox image was
        # never built. create() must fail with a clear SandboxProvisionError naming the
        # image instead of letting `docker run` attempt an unpullable registry pull.
        mock_run.return_value = MagicMock(stdout="", stderr="No such image", returncode=1)

        config = SandboxConfig(name="test-sandbox", template=SandboxTemplate.DEFAULT_BASE)

        with patch.object(DockerSandbox, "_get_image", return_value="posthog-sandbox-base"):
            with pytest.raises(SandboxProvisionError) as exc:
                DockerSandbox.create(config)

        assert exc.value.context["image"] == "posthog-sandbox-base"
        # Surfaced before `docker run` is ever attempted, so no doomed pull happens.
        assert not any("run" in call.args[0] for call in mock_run.call_args_list)

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    def test_get_status_running(self, mock_run):
        mock_run.return_value = MagicMock(stdout="true", returncode=0)

        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        assert sandbox.get_status() == SandboxStatus.RUNNING
        assert sandbox.is_running()

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    def test_get_status_shutdown(self, mock_run):
        mock_run.return_value = MagicMock(stdout="false", returncode=0)

        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        assert sandbox.get_status() == SandboxStatus.SHUTDOWN
        assert not sandbox.is_running()

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    def test_execute_returns_result(self, mock_run):
        mock_run.side_effect = [
            MagicMock(stdout="true", returncode=0),  # is_running check
            MagicMock(stdout="hello world", stderr="", returncode=0),  # execute
        ]

        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        result = sandbox.execute("echo 'hello world'")

        assert result.exit_code == 0
        assert result.stdout == "hello world"
        assert result.stderr == ""

    @patch("products.tasks.backend.logic.services.docker_sandbox.DockerSandbox._run")
    def test_execute_redacts_event_ingest_token_from_error_context(self, mock_run):
        mock_run.side_effect = [
            MagicMock(stdout="true", returncode=0),
            RuntimeError("boom"),
        ]

        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with pytest.raises(SandboxExecutionError) as exc:
            sandbox.execute("env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=secret-token agent-server")

        assert exc.value.context["command"] == "env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=<redacted> agent-server"
        assert "secret-token" not in exc.value.context["command"]

    @pytest.mark.parametrize(
        "repository",
        [
            "PostHog/posthog",
            "org/repo-name",
            "org/repo; echo hacked",
            "org/repo$(whoami)",
            "org'/repo",
            "org/repo`id`",
        ],
    )
    def test_clone_repository_command_escaping(self, repository):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                sandbox.clone_repository(repository, github_token="test-token")
                command = mock_execute.call_args[0][0]

                org, repo = repository.lower().split("/")
                target_path = f"/tmp/workspace/repos/{org}/{repo}"
                org_path = f"/tmp/workspace/repos/{org}"

                assert shlex.quote(target_path) in command
                assert shlex.quote(org_path) in command
                assert shlex.quote(repo) in command

    @pytest.mark.parametrize(
        "shallow,blobless,expected_in_command,not_expected_in_command",
        [
            (True, False, "--depth 1", "--filter=blob:"),
            (False, False, "--filter=blob:limit=128k", "--filter=blob:none"),
            (False, True, "--filter=blob:none", "--filter=blob:limit=128k"),
        ],
    )
    def test_clone_repository_shallow_flag(self, shallow, blobless, expected_in_command, not_expected_in_command):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                sandbox.clone_repository(
                    "PostHog/posthog", github_token="test-token", shallow=shallow, blobless=blobless
                )
                command = mock_execute.call_args[0][0]

                assert expected_in_command in command
                if not_expected_in_command:
                    assert not_expected_in_command not in command

    @pytest.mark.parametrize(
        "repository, tokens, expected_url, expected_parent, expected_dir",
        [
            (
                "PostHog/posthog",
                {"github_token": "gh-token"},
                "https://x-access-token:gh-token@github.com/posthog/posthog.git",
                "/tmp/workspace/repos/posthog",
                "posthog",
            ),
            (
                "Acme/Platform/API",
                {"gitlab_token": "gl-token"},
                "https://oauth2:gl-token@gitlab.com/acme/platform/api.git",
                "/tmp/workspace/repos/acme/platform",
                "api",
            ),
        ],
        ids=["github", "gitlab_nested_group"],
    )
    def test_clone_repository_remote_and_path(self, repository, tokens, expected_url, expected_parent, expected_dir):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                sandbox.clone_repository(repository, **tokens)
                command = mock_execute.call_args[0][0]

        assert f"cd {shlex.quote(expected_parent)} &&" in command
        assert f"{shlex.quote(expected_url)} {shlex.quote(expected_dir)} &&" in command

    def test_clone_repository_branch_flag(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        branch = "feature/branch; echo hacked"

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                sandbox.clone_repository("PostHog/posthog", github_token="test-token", branch=branch)
                command = mock_execute.call_args[0][0]

                assert f"--branch {shlex.quote(branch)}" in command

    @pytest.mark.parametrize(
        "repository,task_id,run_id,mode",
        [
            ("PostHog/posthog", "task-123", "run-456", "background"),
            ("org/repo; echo hacked", "task-123", "run-456", "background"),
            ("PostHog/posthog", "task; echo hacked", "run-456", "background"),
            ("PostHog/posthog", "task-123", "run$(whoami)", "background"),
            ("PostHog/posthog", "task-123", "run-456", "mode`id`"),
        ],
    )
    def test_start_agent_server_command_escaping(self, repository, task_id, run_id, mode):
        import shlex

        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "_setup_agentsh"):
                with patch.object(sandbox, "execute") as mock_execute:
                    mock_execute.return_value = MagicMock(exit_code=0)
                    with patch.object(sandbox, "_wait_for_health_check", return_value=True):
                        sandbox.start_agent_server(repository, task_id, run_id, mode)

                    command = _agent_server_launch_command(mock_execute)

                org, repo = repository.lower().split("/")
                repo_path = f"/tmp/workspace/repos/{org}/{repo}"

                assert shlex.quote(repo_path) in command
                assert shlex.quote(task_id) in command
                assert shlex.quote(run_id) in command
                assert "POSTHOG_SANDBOX_ID=abc123" in command
                assert "--sandboxId" not in command
                assert shlex.quote(mode) in command
                assert "--createPr true" in command

    def test_start_agent_server_preserves_pi_protocol_on_branch_retry(self) -> None:
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(
                sandbox, "write_file", return_value=ExecutionResult(stdout="", stderr="", exit_code=0, error=None)
            ),
            patch.object(sandbox, "execute") as mock_execute,
            patch.object(sandbox, "_launch_and_check", side_effect=[False, True]) as launch,
        ):
            mock_execute.return_value = ExecutionResult(stdout=_preflight_stdout(), stderr="", exit_code=0, error=None)
            sandbox.start_agent_server(
                "posthog/posthog",
                "task-123",
                "run-456",
                branch="main",
                agent_runtime="pi",
            )

        assert launch.call_count == 2
        first_command = launch.call_args_list[0].args[0]
        retry_command = launch.call_args_list[1].args[0]
        assert "--baseBranch main" in first_command
        assert "--baseBranch" not in retry_command
        assert "POSTHOG_AGENT_RUNTIME=pi" in first_command
        assert "POSTHOG_AGENT_RUNTIME=pi" in retry_command

    def test_start_agent_server_rejects_an_image_without_pi_support(self) -> None:
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(
                sandbox, "write_file", return_value=ExecutionResult(stdout="", stderr="", exit_code=0, error=None)
            ),
            patch.object(
                sandbox, "execute", return_value=ExecutionResult(stdout="", stderr="", exit_code=0, error=None)
            ),
            pytest.raises(RuntimeError, match="does not support the Pi runtime"),
        ):
            sandbox.start_agent_server(
                "posthog/posthog",
                "task-123",
                "run-456",
                agent_runtime="pi",
            )

    @parameterized.expand(
        [
            ("fresh", ""),
            ("reused", AGENT_SERVER_PREFLIGHT_REUSE_MARKER),
        ]
    )
    def test_start_agent_server_refuses_a_tool_only_run_on_an_agent_without_it(self, _name: str, stdout: str) -> None:
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(
                sandbox, "write_file", return_value=ExecutionResult(stdout="", stderr="", exit_code=0, error=None)
            ),
            patch.object(
                sandbox, "execute", return_value=ExecutionResult(stdout=stdout, stderr="", exit_code=0, error=None)
            ),
            pytest.raises(ProcessTaskFatalError, match="tool-only"),
        ):
            sandbox.start_agent_server(
                "posthog/posthog",
                "task-123",
                "run-456",
                run_policy='{"tool_only":true,"run_id":"run-456"}',
            )

    def test_parse_repo_mount_map_empty(self):
        with patch.dict(os.environ, {}, clear=True):
            assert parse_sandbox_repo_mount_map() == {}

    def test_parse_repo_mount_map_valid(self, tmp_path):
        with patch.dict(os.environ, {"SANDBOX_REPO_MOUNT_MAP": f"PostHog/posthog:{tmp_path}"}):
            result = parse_sandbox_repo_mount_map()
            assert result == {"posthog/posthog": str(tmp_path)}

    def test_parse_repo_mount_map_multiple(self, tmp_path):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        with patch.dict(os.environ, {"SANDBOX_REPO_MOUNT_MAP": f"Org/repoA:{dir_a}, Org/repoB:{dir_b}"}):
            result = parse_sandbox_repo_mount_map()
            assert result == {"org/repoa": str(dir_a), "org/repob": str(dir_b)}

    def test_parse_repo_mount_map_skips_nonexistent(self):
        with patch.dict(os.environ, {"SANDBOX_REPO_MOUNT_MAP": "Org/repo:/nonexistent/path"}):
            assert parse_sandbox_repo_mount_map() == {}

    def test_parse_repo_mount_map_skips_malformed(self, tmp_path):
        with patch.dict(os.environ, {"SANDBOX_REPO_MOUNT_MAP": f"no-slash:{tmp_path},,bad"}):
            assert parse_sandbox_repo_mount_map() == {}

    def test_clone_repository_skipped_when_mounted(self, tmp_path):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with patch.dict(os.environ, {"SANDBOX_REPO_MOUNT_MAP": f"PostHog/posthog:{tmp_path}"}):
            with patch.object(sandbox, "is_running", return_value=True):
                with patch.object(sandbox, "execute") as mock_execute:
                    result = sandbox.clone_repository("PostHog/posthog", github_token="tok")
                    assert result.exit_code == 0
                    mock_execute.assert_not_called()

    def test_clone_repository_proceeds_when_not_mounted(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with patch.dict(os.environ, {}, clear=True):
            with patch.object(sandbox, "is_running", return_value=True):
                with patch.object(sandbox, "execute") as mock_execute:
                    sandbox.clone_repository("PostHog/posthog", github_token="tok")
                    mock_execute.assert_called_once()

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    def test_create_adds_volume_mounts(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(stdout="abc123container", returncode=0)

        config = SandboxConfig(name="test-sandbox")

        with patch.dict(os.environ, {"SANDBOX_REPO_MOUNT_MAP": f"PostHog/posthog:{tmp_path}"}):
            with patch.object(DockerSandbox, "_get_image", return_value="posthog-sandbox-base"):
                DockerSandbox.create(config)

        docker_run_call = mock_run.call_args_list[-1]
        docker_args = docker_run_call[0][0]
        args_str = " ".join(docker_args)
        assert f"-v {tmp_path}:/tmp/workspace/repos/posthog/posthog" in args_str

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    @pytest.mark.parametrize("strict", [False, True])
    def test_create_mounts_local_skills_for_all_agent_discovery_paths(
        self, mock_run: MagicMock, tmp_path: Path, strict: bool
    ) -> None:
        mock_run.return_value = MagicMock(stdout="abc123container", returncode=0)
        skill_dir = tmp_path / "example-skill"
        skill_dir.mkdir()

        with (
            patch.dict(
                os.environ,
                {
                    ENV_LOCAL_SKILLS_HOST_PATH: str(tmp_path),
                    **(
                        {ENV_EVAL_SKILLS_MANIFEST: "manifest.json", "POSTHOG_DESKTOP_SKILLS": "local"} if strict else {}
                    ),
                },
            ),
            patch.object(DockerSandbox, "_get_image", return_value="posthog-sandbox-base"),
        ):
            DockerSandbox.create(SandboxConfig(name="test-sandbox"))

        docker_args = mock_run.call_args_list[-1][0][0]
        for discovery_path in (
            "/scripts/plugins/posthog/skills",
            "/root/.claude/skills",
            "/root/.agents/skills",
        ):
            expected = f"{tmp_path}:{discovery_path}:ro" if strict else f"{skill_dir}:{discovery_path}/example-skill:ro"
            assert expected in docker_args

    @patch("products.tasks.backend.logic.services.docker_sandbox.subprocess.run")
    def test_create_skips_local_skill_mounts_when_bundled_skills_disabled(self, mock_run, tmp_path) -> None:
        mock_run.return_value = MagicMock(stdout="abc123container", returncode=0)
        skill_dir = tmp_path / "sample-skill"
        skill_dir.mkdir()
        config = SandboxConfig(
            name="test-sandbox",
            environment_variables={ENV_DISABLE_BUNDLED_SKILLS: "1"},
        )

        with (
            patch.dict(os.environ, {ENV_LOCAL_SKILLS_HOST_PATH: str(tmp_path)}),
            patch.object(DockerSandbox, "_get_image", return_value="posthog-sandbox-base"),
        ):
            DockerSandbox.create(config)

        docker_args = mock_run.call_args_list[-1][0][0]
        assert str(skill_dir) not in " ".join(docker_args)

    def test_start_agent_server_clears_bundled_skills_before_launch(self) -> None:
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(
            name="test",
            environment_variables={ENV_DISABLE_BUNDLED_SKILLS: "1"},
        )
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True), patch.object(sandbox, "execute") as mock_execute:
            mock_execute.return_value = ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)
            sandbox.start_agent_server("posthog/posthog", "task-123", "run-456", wait_for_health=False)

        commands = [call.args[0] for call in mock_execute.call_args_list]
        clear_index = next(
            index for index, command in enumerate(commands) if "rm -rf" in command and "skills" in command
        )
        launch_index = next(
            index for index, command in enumerate(commands) if "./node_modules/.bin/agent-server" in command
        )
        assert clear_index < launch_index

    def test_start_agent_server_rejects_unverified_skills_before_reusing_a_server(self) -> None:
        sandbox = DockerSandbox.__new__(DockerSandbox)
        with (
            patch.object(sandbox, "_validate_agent_server_launch"),
            patch.object(
                sandbox,
                "_agent_server_preflight",
                return_value=AgentServerPreflight(reused=True, capabilities=frozenset()),
            ),
            patch(
                "products.tasks.backend.logic.services.agent_server_launcher.verify_eval_skills",
                side_effect=RuntimeError("Snapshot mismatch"),
            ),
            pytest.raises(RuntimeError, match="Snapshot mismatch"),
        ):
            sandbox.start_agent_server(None, "task", "run")

    def test_start_agent_server_without_domains_skips_agentsh(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                mock_execute.return_value = ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)
                with patch.object(sandbox, "_setup_agentsh") as mock_setup_agentsh:
                    sandbox.start_agent_server(
                        "posthog/posthog",
                        "task-123",
                        "run-456",
                        "background",
                    )

        mock_setup_agentsh.assert_not_called()
        command = _agent_server_launch_command(mock_execute)
        assert "--createPr true" in command
        assert "agentsh exec" not in command
        assert "nohup" in command
        assert "./node_modules/.bin/agent-server" in command

    def test_start_agent_server_wraps_with_agentsh_when_domains_provided(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                mock_execute.return_value = ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)
                with patch.object(sandbox, "_setup_agentsh") as mock_setup_agentsh:
                    sandbox.start_agent_server(
                        "posthog/posthog",
                        "task-123",
                        "run-456",
                        "background",
                        allowed_domains=["example.com"],
                    )

        mock_setup_agentsh.assert_called_once_with("/tmp/workspace", ["example.com"])
        command = _agent_server_launch_command(mock_execute)
        assert "--createPr true" in command
        assert "--allowedDomains example.com" in command
        assert "agentsh exec" in command

    def test_start_agent_server_wraps_with_agentsh_when_domains_empty(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                mock_execute.return_value = ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)
                with patch.object(sandbox, "_setup_agentsh") as mock_setup_agentsh:
                    sandbox.start_agent_server(
                        "posthog/posthog",
                        "task-123",
                        "run-456",
                        "background",
                        allowed_domains=[],
                    )

        mock_setup_agentsh.assert_called_once_with("/tmp/workspace", [])
        command = _agent_server_launch_command(mock_execute)
        assert "--allowedDomains" not in command
        assert "agentsh exec" in command

    def test_setup_agentsh_disables_ptrace_in_docker(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")

        with (
            patch(
                "products.tasks.backend.logic.services.docker_sandbox.generate_config_yaml", return_value="config"
            ) as mock_config,
            patch("products.tasks.backend.logic.services.docker_sandbox.generate_policy_yaml", return_value="policy"),
            patch("products.tasks.backend.logic.services.docker_sandbox.generate_env_wrapper", return_value="wrapper"),
            patch("products.tasks.backend.logic.services.docker_sandbox.build_setup_script", return_value="setup"),
            patch.object(sandbox, "write_file") as mock_write_file,
            patch.object(sandbox, "execute") as mock_execute,
        ):
            mock_execute.side_effect = [
                ExecutionResult(stdout="", stderr="", exit_code=0, error=None),
                ExecutionResult(stdout="", stderr="", exit_code=0, error=None),
                ExecutionResult(stdout="", stderr="", exit_code=0, error=None),
                ExecutionResult(stdout="", stderr="", exit_code=0, error=None),
                ExecutionResult(stdout="session-123", stderr="", exit_code=0, error=None),
            ]

            sandbox._setup_agentsh("/tmp/workspace", ["example.com"])

        mock_config.assert_called_once_with(enable_ptrace=False)
        mock_write_file.assert_any_call("/etc/agentsh/config.yaml", b"config")

    @pytest.mark.parametrize(
        ("create_pr", "expected_flag"),
        [
            (True, "--createPr true"),
            (False, "--createPr false"),
        ],
    )
    def test_start_agent_server_passes_create_pr_flag(self, create_pr: bool, expected_flag: str):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                mock_execute.return_value = ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)
                sandbox.start_agent_server(
                    "posthog/posthog",
                    "task-123",
                    "run-456",
                    "background",
                    create_pr=create_pr,
                )

        command = _agent_server_launch_command(mock_execute)
        assert expected_flag in command

    def test_start_agent_server_includes_runtime_environment_variables(self):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                mock_execute.return_value = ExecutionResult(
                    stdout=_preflight_stdout(), stderr="", exit_code=0, error=None
                )
                sandbox.start_agent_server(
                    "posthog/posthog",
                    "task-123",
                    "run-456",
                    "background",
                    agent_runtime="pi",
                    runtime_adapter="codex",
                    provider="openai",
                    model="gpt-5.3-codex",
                    reasoning_effort="medium",
                    context_window="1m",
                    fast_mode=True,
                    initial_permission_mode="plan",
                    event_ingest_token="ingest-token",
                    event_ingest_url="http://localhost:8003",
                )

        command = _agent_server_launch_command(mock_execute)
        assert "POSTHOG_AGENT_RUNTIME=pi" in command
        assert "POSTHOG_SANDBOX_ID=abc123" in command
        assert "POSTHOG_CODE_RUNTIME_ADAPTER=codex" in command
        assert "POSTHOG_CODE_PROVIDER=openai" in command
        assert "POSTHOG_CODE_MODEL=gpt-5.3-codex" in command
        assert "POSTHOG_CODE_REASONING_EFFORT=medium" in command
        assert "POSTHOG_CODE_CONTEXT_WINDOW=1m" in command
        assert "POSTHOG_CODE_FAST_MODE=true" in command
        assert "POSTHOG_CODE_INITIAL_PERMISSION_MODE=plan" in command
        assert "POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=ingest-token" in command
        # The host proxy URL is rewritten so it resolves from inside the container.
        assert "POSTHOG_TASK_RUN_EVENT_INGEST_URL=http://host.docker.internal:8003" in command

    @pytest.mark.parametrize(
        "fast_mode, expected_env",
        [
            (False, "POSTHOG_CODE_FAST_MODE=false"),
            (None, None),
        ],
    )
    def test_start_agent_server_fast_mode_env(self, fast_mode, expected_env):
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox._container_id = "abc123"
        sandbox.id = "abc123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._host_port = 12345

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                mock_execute.return_value = ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)
                sandbox.start_agent_server(
                    "posthog/posthog",
                    "task-123",
                    "run-456",
                    "background",
                    fast_mode=fast_mode,
                )

        command = _agent_server_launch_command(mock_execute)
        if expected_env is not None:
            assert expected_env in command
        else:
            assert "POSTHOG_CODE_FAST_MODE" not in command


@pytest.mark.skipif(is_ci() or not docker_available(), reason="Docker sandbox tests only run locally, not in CI")
class TestDockerSandboxIntegration:
    """Integration tests that require Docker. Only run locally, not in CI."""

    def test_create_execute_destroy_lifecycle(self):
        config = SandboxConfig(
            name="posthog-test-docker-lifecycle",
            template=SandboxTemplate.DEFAULT_BASE,
        )

        sandbox = DockerSandbox.create(config)

        try:
            assert sandbox.id is not None
            assert sandbox.get_status() == SandboxStatus.RUNNING
            assert sandbox.is_running()

            result = sandbox.execute("echo 'Hello World'")
            assert result.exit_code == 0
            assert "Hello World" in result.stdout
        finally:
            sandbox.destroy()

        assert sandbox.get_status() == SandboxStatus.SHUTDOWN

    @pytest.mark.parametrize(
        "command,expected_exit_code,expected_in_stdout",
        [
            ("echo 'test'", 0, "test"),
            ("pwd", 0, "/tmp/workspace"),
        ],
    )
    def test_command_execution(self, command, expected_exit_code, expected_in_stdout):
        config = SandboxConfig(name="posthog-test-docker-commands")

        with DockerSandbox.create(config) as sandbox:
            result = sandbox.execute(command)
            assert result.exit_code == expected_exit_code
            assert expected_in_stdout in result.stdout

    def test_context_manager_auto_cleanup(self):
        config = SandboxConfig(name="posthog-test-docker-context")

        with DockerSandbox.create(config) as sandbox:
            assert sandbox.is_running()
            sandbox_id = sandbox._container_id

        result = subprocess.run(
            ["docker", "inspect", sandbox_id],
            capture_output=True,
        )
        assert result.returncode != 0

    def test_environment_variables_passed(self):
        config = SandboxConfig(
            name="posthog-test-docker-env",
            environment_variables={
                "TEST_VAR": "test_value",
                "POSTHOG_API_URL": "http://localhost:8000",
            },
        )

        with DockerSandbox.create(config) as sandbox:
            result = sandbox.execute("echo $TEST_VAR")
            assert "test_value" in result.stdout

            result = sandbox.execute("echo $POSTHOG_API_URL")
            assert "host.docker.internal" in result.stdout

    def test_snapshot_create_and_use(self):
        config = SandboxConfig(name="posthog-test-docker-snapshot")

        with DockerSandbox.create(config) as sandbox:
            sandbox.execute("echo 'snapshot test' > /tmp/snapshot_file.txt")
            snapshot_id = sandbox.create_snapshot()

        assert snapshot_id is not None

        try:
            result = subprocess.run(
                ["docker", "images", "-q", f"posthog-sandbox-snapshot:{snapshot_id}"],
                capture_output=True,
                text=True,
            )
            assert result.stdout.strip() != ""
        finally:
            DockerSandbox.delete_snapshot(snapshot_id)


class TestPinnedAgentVersion:
    def test_reads_a_semver_from_the_base_dockerfile(self) -> None:
        version = _pinned_agent_version(_base_dockerfile_path())

        assert version is not None
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
        assert pinned_agent_version.__wrapped__() == version

    def test_ignores_lines_that_are_not_the_arg(self, tmp_path: Path) -> None:
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text("FROM scratch\nENV AGENT_VERSION=1.2.3\n# ARG AGENT_VERSION=4.5.6\n")

        assert _pinned_agent_version(str(dockerfile)) is None

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            (None, None),
            ("FROM scratch\nARG AGENT_VERSION=9.8.7\nRUN true\n", "9.8.7"),
        ],
    )
    def test_pinned_agent_version_reads_the_configured_dockerfile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str | None, expected: str | None
    ) -> None:
        dockerfile = tmp_path / "Dockerfile.sandbox-base"
        if source is not None:
            dockerfile.write_text(source)
        monkeypatch.setattr(sandbox_module, "SANDBOX_BASE_DOCKERFILE_PATH", dockerfile)
        pinned_agent_version.cache_clear()
        try:
            assert pinned_agent_version() == expected
        finally:
            pinned_agent_version.cache_clear()
