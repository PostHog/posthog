import re
import json
import stat
import shlex
import base64
import asyncio
import builtins
import subprocess
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.test import override_settings

from modal import (
    Client as ModalClient,
    OutboundPolicy,
    OutboundRoute,
    Probe,
    Sandbox as ModalSandboxHandle,
)
from modal.exception import (
    ConnectionError as ModalConnectionError,
    InvalidError as ModalInvalidError,
    NotFoundError as ModalNotFoundError,
    ResourceExhaustedError as ModalResourceExhaustedError,
    ServiceError as ModalServiceError,
    TimeoutError as ModalTimeoutError,
)
from modal.types import (
    FileInfo as ModalFileInfo,
    FileType as ModalFileType,
)
from modal_proto import api_pb2
from parameterized import parameterized
from python_socks import ProxyError as SocksProxyError
from requests.exceptions import (
    ConnectionError,
    ProxyError as RequestsProxyError,
    Timeout,
)

from posthog.temporal.common.posthog_client import is_expected_activity_failure
from posthog.utils import get_instance_region

from products.tasks.backend.constants import DEFAULT_SANDBOX_WORKING_DIR
from products.tasks.backend.dev_stack_image_models import DevStackImageTarget
from products.tasks.backend.exceptions import (
    ProcessTaskFatalError,
    SandboxControlPlaneError,
    SandboxControlPlaneUnavailableError,
    SandboxExecutionError,
    SandboxNetworkPolicyError,
    SandboxNotFoundError,
    SandboxProvisionError,
    SandboxRateLimitedError,
    SandboxTimeoutError,
    SnapshotCreationError,
    SnapshotFileLimitExceededError,
    SnapshotTimeoutError,
)
from products.tasks.backend.logic.services.agent_server_launcher import (
    AGENT_SERVER_HEALTH_MAX_ATTEMPTS,
    AGENT_SERVER_LAUNCH_CAPABILITIES,
    AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX,
    AGENT_SERVER_PREFLIGHT_CREDENTIAL_EXIT_CODE,
    AGENT_SERVER_PREFLIGHT_REUSE_MARKER,
    HOST_PRESSURE_PROBE_SCRIPT,
    STARTUP_LOG_MAX_BYTES,
    _egress_failure_reason,
)
from products.tasks.backend.logic.services.local_packages import LocalPackage
from products.tasks.backend.logic.services.local_skills import ENV_DISABLE_BUNDLED_SKILLS
from products.tasks.backend.logic.services.memory_watchdog import (
    MEMORY_WATCHDOG_MISSING_MARKER,
    MEMORY_WATCHDOG_PATH,
    build_memory_watchdog_start_command,
)
from products.tasks.backend.logic.services.modal_provision_diagnostics import (
    MAX_PROVISION_LOG_EXCERPT_LINES,
    summarize_modal_output,
)
from products.tasks.backend.logic.services.modal_sandbox import (
    _GHCR_RESOLVE_MAX_ATTEMPTS,
    AGENT_SERVER_PORT,
    CPU_BILLING_SAMPLER_PATH,
    CPU_BILLING_STATE_PATH,
    DEFAULT_MODAL_REGION,
    DIRECTORY_SNAPSHOT_TIMEOUT_SECONDS,
    FILESYSTEM_SNAPSHOT_TIMEOUT_SECONDS,
    PUBLISHED_IMAGE_SNAPSHOT_TIMEOUT_SECONDS,
    READINESS_PROBE_INTERVAL_MS,
    READINESS_PROBE_TIMEOUT_SECONDS,
    RUNNING_STATUS_CACHE_SECONDS,
    SANDBOX_IMAGE,
    UNREADY_TERMINATE_MAX_ATTEMPTS,
    ModalSandbox,
    _attach_local_package_mounts,
    _expand_wildcard_apex_domains,
    _get_modal_region,
    _get_sandbox_image_reference,
    _image_ref_cache,
    _merge_runtime_dependency_specs,
    _pep723_script_header,
    _resource_create_kwargs,
    _session_init_probe_hosts,
)
from products.tasks.backend.logic.services.sandbox import (
    CLAUDE_CREDENTIAL_UNAVAILABLE_MESSAGE,
    CODEX_CREDENTIAL_UNAVAILABLE_MESSAGE,
    AgentServerResult,
    ClonePhases,
    ExecutionResult,
    SandboxConfig,
    SandboxDirEntry,
    SandboxTemplate,
    SandboxWorkload,
    health_check_timeout_seconds,
    parse_clone_phases,
)
from products.tasks.backend.logic.services.startup_failure import AgentServerStartupError


def _agent_server_launch_command(mock_execute: Any) -> str:
    """Return the agent-server launch command among the execute calls.

    start_agent_server writes the BASH_ENV script (one execute call) before
    launching the server, so the launch is no longer the first execute call.
    """
    for call in mock_execute.call_args_list:
        command = call.args[0]
        if "./node_modules/.bin/agent-server" in command:
            return command
    raise AssertionError("agent-server launch command not found among execute calls")


def _decoded_command(command: str) -> str:
    encoded = re.search(r"printf %s ([A-Za-z0-9+/=]+) \| base64 -d", command)
    return base64.b64decode(encoded.group(1)).decode() if encoded else command


def _is_preflight_command(command: str) -> bool:
    return AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX in _decoded_command(command)


def _preflight_stdout(*, reused: bool = False, capabilities: tuple[str, ...] = AGENT_SERVER_LAUNCH_CAPABILITIES) -> str:
    lines = [f"{AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX}{capability}" for capability in capabilities]
    if reused:
        lines.append(AGENT_SERVER_PREFLIGHT_REUSE_MARKER)
    return "\n".join(lines)


def _mock_token_response(status_code: int = 200, token: str | None = "test-token"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {"token": token} if token else {}
    return resp


def _mock_manifest_response(status_code: int = 200, digest: str | None = "sha256:abc123"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {"Docker-Content-Digest": digest} if digest else {}
    return resp


def _ghcr_side_effect(
    token_resp: Any = None,
    manifest_resp: Any = None,
    token_exc: Exception | None = None,
    manifest_exc: Exception | None = None,
):
    """Build a `requests.get` side effect that answers token vs manifest calls
    consistently no matter how many times it is called, so the test stays valid
    regardless of the (bounded) `_GHCR_RESOLVE_MAX_ATTEMPTS` retry cap.
    """

    def _side(url: str, *args: Any, **kwargs: Any) -> Any:
        if "/token" in url:
            if token_exc is not None:
                raise token_exc
            return token_resp
        if manifest_exc is not None:
            raise manifest_exc
        return manifest_resp

    return _side


class TestGetSandboxImageReference:
    def setup_method(self):
        _image_ref_cache.clear()

    @pytest.fixture(autouse=True)
    def _no_backoff_sleep(self):
        with patch("products.tasks.backend.logic.services.modal_sandbox.time.sleep"):
            yield

    def test_returns_digest_reference_on_success(self):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=[_mock_token_response(), _mock_manifest_response(digest="sha256:abc123")],
        ):
            result = _get_sandbox_image_reference()

        assert result == f"{SANDBOX_IMAGE}@sha256:abc123"

    @pytest.mark.parametrize("status_code", [401, 403, 404, 500, 502, 503])
    def test_fails_closed_on_token_request_failure(self, status_code: int):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            return_value=_mock_token_response(status_code=status_code),
        ) as mock_get:
            with pytest.raises(SandboxProvisionError, match="refusing to fall back to the mutable"):
                _get_sandbox_image_reference()

        assert mock_get.call_count == _GHCR_RESOLVE_MAX_ATTEMPTS

    def test_fails_closed_when_token_missing(self):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            return_value=_mock_token_response(token=None),
        ):
            with pytest.raises(SandboxProvisionError):
                _get_sandbox_image_reference()

    @pytest.mark.parametrize("status_code", [401, 403, 404, 500, 502, 503])
    def test_fails_closed_on_manifest_request_failure(self, status_code: int):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=_ghcr_side_effect(
                token_resp=_mock_token_response(),
                manifest_resp=_mock_manifest_response(status_code=status_code),
            ),
        ):
            with pytest.raises(SandboxProvisionError):
                _get_sandbox_image_reference()

    def test_fails_closed_when_digest_header_missing(self):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=_ghcr_side_effect(
                token_resp=_mock_token_response(),
                manifest_resp=_mock_manifest_response(digest=None),
            ),
        ):
            with pytest.raises(SandboxProvisionError):
                _get_sandbox_image_reference()

    @pytest.mark.parametrize(
        "exception",
        [
            ConnectionError("Connection refused"),
            Timeout("Request timed out"),
            Exception("Unknown error"),
        ],
    )
    def test_fails_closed_on_request_exception(self, exception: Exception):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=exception,
        ):
            with pytest.raises(SandboxProvisionError):
                _get_sandbox_image_reference()

    def test_retries_transient_failure_then_succeeds(self):
        attempts = {"token": 0}

        def _side(url: str, *args: Any, **kwargs: Any) -> Any:
            if "/token" in url:
                attempts["token"] += 1
                if attempts["token"] == 1:
                    return _mock_token_response(status_code=503)
                return _mock_token_response()
            return _mock_manifest_response(digest="sha256:recovered")

        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=_side,
        ):
            result = _get_sandbox_image_reference()

        assert result == f"{SANDBOX_IMAGE}@sha256:recovered"
        assert attempts["token"] == 2  # failed once, succeeded on retry

    def test_failure_is_not_cached(self):
        """A failed resolution must re-attempt on the next call (never cache the failure)."""
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            return_value=_mock_token_response(status_code=503),
        ):
            with pytest.raises(SandboxProvisionError):
                _get_sandbox_image_reference()

        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=[_mock_token_response(), _mock_manifest_response(digest="sha256:after")],
        ):
            result = _get_sandbox_image_reference()

        assert result == f"{SANDBOX_IMAGE}@sha256:after"

    def test_caches_result_across_calls(self):
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=[_mock_token_response(), _mock_manifest_response(digest="sha256:cached123")],
        ) as mock_get:
            result1 = _get_sandbox_image_reference()
            result2 = _get_sandbox_image_reference()
            result3 = _get_sandbox_image_reference()

        assert result1 == result2 == result3 == f"{SANDBOX_IMAGE}@sha256:cached123"
        assert mock_get.call_count == 2  # token + manifest, called only once due to cache

    def test_re_resolves_after_cache_expiry(self):
        """After TTL expiry (simulated via clear), a fresh GHCR query picks up the new digest."""
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.requests.get",
            side_effect=[
                _mock_token_response(),
                _mock_manifest_response(digest="sha256:old"),
                _mock_token_response(),
                _mock_manifest_response(digest="sha256:new"),
            ],
        ) as mock_get:
            result1 = _get_sandbox_image_reference()
            assert result1 == f"{SANDBOX_IMAGE}@sha256:old"
            assert mock_get.call_count == 2

            _image_ref_cache.clear()

            result2 = _get_sandbox_image_reference()
            assert result2 == f"{SANDBOX_IMAGE}@sha256:new"
            assert mock_get.call_count == 4


class TestGetSandboxImageReferenceIntegration:
    def setup_method(self):
        _image_ref_cache.clear()

    @pytest.mark.xfail(
        reason="Flaky: depends on GHCR availability. Remove this mark when we've figured out a less flaky approach"
    )
    def test_resolves_digest_from_ghcr(self):
        result = _get_sandbox_image_reference()

        assert result.startswith(f"{SANDBOX_IMAGE}@sha256:")
        digest_part = result.split("@")[1]
        assert digest_part.startswith("sha256:")
        assert len(digest_part) == 71  # "sha256:" + 64 hex chars


class TestStamphogReviewImageDeps:
    def test_reads_the_dependency_header_of_the_real_engine_script(self) -> None:
        header = _pep723_script_header(Path(settings.STAMPHOG_REVIEW_ENGINE_SCRIPT))

        lines = header.splitlines()
        assert lines[0] == "# /// script"
        assert lines[-1] == "# ///"
        assert any(line.startswith("# dependencies = [") for line in lines)


class TestGetModalRegion:
    @pytest.mark.parametrize(
        "cloud_deployment,expected_region",
        [
            ("EU", "eu-west"),
            ("US", "us-east"),
            ("DEV", DEFAULT_MODAL_REGION),
            (None, DEFAULT_MODAL_REGION),
            ("LOCAL", DEFAULT_MODAL_REGION),
        ],
    )
    def test_returns_correct_region(self, cloud_deployment, expected_region):
        with patch("products.tasks.backend.logic.services.modal_sandbox.CLOUD_DEPLOYMENT", cloud_deployment):
            assert _get_modal_region() == expected_region


class TestAttachLocalPackageMounts:
    @pytest.mark.parametrize(
        "existing,candidate",
        [
            ("github:example/runtime#v1", "github:example/runtime#v2"),
            ("git+https://example.com/runtime.git#v1", "git+https://example.com/runtime.git#v2"),
            ("file:../runtime-v1", "file:../runtime-v2"),
            ("https://example.com/runtime-v1.tgz", "https://example.com/runtime-v2.tgz"),
            ("npm:runtime-v1@^1.0.0", "npm:runtime-v2@^1.0.0"),
            ("latest", "next"),
        ],
    )
    def test_rejects_conflicting_non_semver_runtime_dependency_specs(self, existing: str, candidate: str) -> None:
        with pytest.raises(ValueError, match="Conflicting non-semver runtime dependency specs for runtime"):
            _merge_runtime_dependency_specs("runtime", existing, candidate)

    def test_installs_runtime_dependencies_before_mounting_local_builds(self, tmp_path: Path) -> None:
        source_path = tmp_path / "agent"
        build_output_path = source_path / "dist"
        build_output_path.mkdir(parents=True)
        (source_path / "package.json").write_text(
            json.dumps(
                {
                    "name": "@posthog/agent",
                    "bin": {"agent-server": "./dist/server/bin.js"},
                    "dependencies": {
                        "@openai/codex": "0.140.0",
                        "custom-runtime": "github:example/custom-runtime#v1.2.3",
                        "@posthog/shared": "workspace:*",
                        "zod": "^4.2.0",
                    },
                }
            )
        )
        package = LocalPackage(
            name="agent",
            source_path=source_path,
            sandbox_install_path="/scripts/node_modules/@posthog/agent",
        )
        shared_source_path = tmp_path / "shared"
        shared_build_output_path = shared_source_path / "dist"
        shared_build_output_path.mkdir(parents=True)
        (shared_source_path / "package.json").write_text(json.dumps({"dependencies": {"zod": "^4.1.12"}}))
        shared_package = LocalPackage(
            name="shared",
            source_path=shared_source_path,
            sandbox_install_path="/scripts/node_modules/@posthog/shared",
        )
        base_image = MagicMock()
        system_dependency_image = MagicMock()
        dependency_image = MagicMock()
        linked_image = MagicMock()
        mounted_image = MagicMock()
        final_image = MagicMock()
        base_image.apt_install.return_value = system_dependency_image
        system_dependency_image.run_commands.return_value = dependency_image
        dependency_image.run_commands.return_value = linked_image
        linked_image.add_local_dir.return_value = mounted_image
        mounted_image.add_local_dir.return_value = final_image

        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.get_local_posthog_code_packages",
            return_value=(package, shared_package),
        ):
            result = _attach_local_package_mounts(base_image, SandboxTemplate.DEFAULT_BASE)

        base_image.apt_install.assert_called_once_with("musl")
        command = system_dependency_image.run_commands.call_args.args[0]
        command_parts = shlex.split(command)
        assert command_parts[:2] == ["node", "-e"]
        assert json.loads(command_parts[3]) == {
            "@openai/codex": "0.140.0",
            "custom-runtime": "github:example/custom-runtime#v1.2.3",
            "zod": "^4.2.0 ^4.1.12",
        }
        assert "npm install --prefix /scripts" in command
        assert "[ -d " not in command
        assert "@openai/codex@0.140.0" not in command
        assert "custom-runtime@github:" not in command
        assert "@posthog/shared" not in command
        dependency_image.run_commands.assert_called_once_with(
            "ln -sfn ../@posthog/agent/dist/server/bin.js /scripts/node_modules/.bin/agent-server"
        )
        linked_image.add_local_dir.assert_called_once_with(
            str(build_output_path),
            "/scripts/node_modules/@posthog/agent/dist",
            copy=False,
        )
        mounted_image.add_local_dir.assert_called_once_with(
            str(shared_build_output_path),
            "/scripts/node_modules/@posthog/shared/dist",
            copy=False,
        )
        assert result is final_image

    def test_mount_only_overlay_adds_no_build_layers(self, tmp_path: Path) -> None:
        # Sandbox filesystem snapshots (resume snapshots, the published dev-stack image)
        # cannot take Modal build steps — a run_commands/apt_install layer fails the image
        # build at sandbox create and forfeits the snapshot. Mount-only must stay build-free
        # even when the local packages declare registry dependencies.
        source_path = tmp_path / "agent"
        build_output_path = source_path / "dist"
        build_output_path.mkdir(parents=True)
        (source_path / "package.json").write_text(
            json.dumps({"dependencies": {"@openai/codex": "0.140.0", "zod": "^4.2.0"}})
        )
        package = LocalPackage(
            name="agent",
            source_path=source_path,
            sandbox_install_path="/scripts/node_modules/@posthog/agent",
        )
        snapshot_image = MagicMock()
        mounted_image = MagicMock()
        snapshot_image.add_local_dir.return_value = mounted_image

        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.get_local_posthog_code_packages",
            return_value=(package,),
        ):
            result = _attach_local_package_mounts(snapshot_image, SandboxTemplate.VM_BASE, install_dependencies=False)

        snapshot_image.apt_install.assert_not_called()
        snapshot_image.run_commands.assert_not_called()
        snapshot_image.add_local_dir.assert_called_once_with(
            str(build_output_path),
            "/scripts/node_modules/@posthog/agent/dist",
            copy=False,
        )
        assert result is mounted_image


class TestModalSandboxAgentServer:
    def test_probe_sandbox_cannot_start_agent_server(self, mock_sandbox: Any) -> None:
        mock_sandbox.config = SandboxConfig(
            name="probe", template=SandboxTemplate.SLIM_BASE, vm_runtime=True, agent_egress_probe=True
        )
        with pytest.raises(RuntimeError, match="cannot launch an agent server"):
            mock_sandbox.start_agent_server(repository=None, task_id="task", run_id="run")

    @pytest.fixture
    def mock_sandbox(self) -> Any:
        mock_modal_sandbox = MagicMock()
        mock_modal_sandbox.object_id = "test-sandbox-id"
        mock_modal_sandbox.poll.return_value = None

        mock_credentials = MagicMock()
        mock_credentials.url = "https://test-sandbox.modal.run"
        mock_credentials.token = "test-connect-token-abc123"
        mock_modal_sandbox.create_connect_token.return_value = mock_credentials

        config = SandboxConfig(name="test-sandbox")
        with patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()):
            return ModalSandbox(sandbox=mock_modal_sandbox, config=config)

    @pytest.mark.parametrize(
        "template,purpose",
        [(SandboxTemplate.STREAMLIT_BASE, ""), (SandboxTemplate.DEFAULT_BASE, "dev_stack_image_bake")],
    )
    @override_settings(TASKS_SANDBOX_PERSISTENT_FILESYSTEM_ENABLED=True)
    def test_non_task_template_does_not_initialize_task_filesystem(
        self, mock_sandbox: Any, template: SandboxTemplate, purpose: str
    ) -> None:
        mock_sandbox.config.template = template
        mock_sandbox.config.metadata = {"purpose": purpose}
        with patch.object(mock_sandbox, "execute") as execute, patch.object(mock_sandbox, "write_file") as write:
            mock_sandbox._prepare_task_filesystem()
        execute.assert_not_called()
        write.assert_not_called()

    @pytest.mark.parametrize(
        "enabled,restored,compatible",
        [
            (False, False, True),
            (True, False, True),
            (True, False, False),
            (True, True, True),
            (True, True, False),
        ],
    )
    def test_initializes_only_compatible_task_filesystems(
        self, mock_sandbox: Any, enabled: bool, restored: bool, compatible: bool
    ) -> None:
        mock_sandbox.config.snapshot_restored = restored
        with (
            override_settings(TASKS_SANDBOX_PERSISTENT_FILESYSTEM_ENABLED=enabled),
            patch.object(
                mock_sandbox,
                "execute",
                return_value=ExecutionResult(
                    stdout="1" if compatible else "", stderr="", exit_code=0 if compatible else 1
                ),
            ) as execute,
            patch.object(mock_sandbox, "_write_required_file") as write,
        ):
            mock_sandbox._prepare_task_filesystem()
        initialize = compatible and (restored or enabled)
        assert write.call_count == int(initialize)
        if restored or enabled:
            assert ("initialize gvisor" in execute.call_args.args[0]) == initialize
            assert ("test -f" if restored else "test -d") in execute.call_args_list[0].args[0]
        else:
            execute.assert_not_called()

    def test_get_connect_credentials_success(self, mock_sandbox: Any):
        result = mock_sandbox.get_connect_credentials()

        assert isinstance(result, AgentServerResult)
        assert result.url == "https://test-sandbox.modal.run"
        assert result.token == "test-connect-token-abc123"
        assert mock_sandbox.sandbox_url == "https://test-sandbox.modal.run"

        mock_sandbox._sandbox.create_connect_token.assert_called_once_with()

    def test_get_connect_credentials_raises_when_not_running(self, mock_sandbox: Any):
        mock_sandbox._sandbox.poll.return_value = 0

        with pytest.raises(RuntimeError, match="Sandbox not in running state"):
            mock_sandbox.get_connect_credentials()

    @pytest.mark.parametrize("method_name", ["execute", "execute_stream"])
    def test_execution_redacts_event_ingest_token_from_error_context(self, mock_sandbox: Any, method_name: str):
        mock_sandbox._sandbox.exec.side_effect = RuntimeError("failed POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=secret-token")

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception") as capture_exception,
            pytest.raises(SandboxExecutionError) as exc,
        ):
            getattr(mock_sandbox, method_name)("env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=secret-token agent-server")

        assert exc.value.context["command"] == "env POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=<redacted> agent-server"
        assert exc.value.context["error"] == "failed POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=<redacted>"
        assert "secret-token" not in exc.value.context["command"]
        assert "secret-token" not in exc.value.context["error"]
        capture_exception.assert_not_called()

    def test_execution_redacts_mcp_credentials_from_error_context(self, mock_sandbox: Any):
        command = 'agent-server --mcpServers \'[{"headers":{"Authorization":"Bearer secret-token"}}]\''
        mock_sandbox._sandbox.exec.side_effect = RuntimeError(f"failed {command}")

        with pytest.raises(SandboxExecutionError) as exc:
            mock_sandbox.execute(command)

        assert "secret-token" not in exc.value.context["command"]
        assert "secret-token" not in exc.value.context["error"]
        assert "--mcpServers <redacted>" in exc.value.context["command"]
        assert "--mcpServers <redacted>" in exc.value.context["error"]

    def test_execute_raises_timeout_when_modal_reports_minus_one(self, mock_sandbox: Any):
        process = MagicMock(returncode=-1)
        process.wait.return_value = -1
        process.stdout.read.return_value = ""
        process.stderr.read.return_value = ""
        mock_sandbox._sandbox.exec.return_value = process

        with (
            patch("products.tasks.backend.exceptions.capture_exception") as capture_exception,
            pytest.raises(SandboxTimeoutError) as exc,
        ):
            mock_sandbox.execute("sleep 999", timeout_seconds=5)

        assert exc.value.context["timeout_seconds"] == 5
        capture_exception.assert_not_called()

    def test_start_agent_server_launch_timeout_carries_startup_diagnostics(self, mock_sandbox: Any):
        launch_timeout = SandboxTimeoutError(
            "Execution timed out after 155 seconds",
            {"sandbox_id": mock_sandbox.id},
            cause=TimeoutError("exec returned -1"),
            capture=False,
        )

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "./node_modules/.bin/agent-server" in command:
                raise launch_timeout
            if command.startswith("SECONDS=0"):
                return ExecutionResult(stdout="", stderr="", exit_code=1, error=None)
            if "agent-server.log" in command:
                return ExecutionResult(stdout="", stderr="", exit_code=0, error=None)
            if "http_code=" in command:
                return ExecutionResult(
                    stdout="ai-gateway.us.posthog.com http_code=200", stderr="", exit_code=0, error=None
                )
            return ExecutionResult(stdout='{"status":"ok","hasSession":false}', stderr="", exit_code=0, error=None)

        mock_sandbox.execute = MagicMock(side_effect=_exec)

        with (
            patch("products.tasks.backend.exceptions.capture_exception") as capture_exception,
            pytest.raises(SandboxTimeoutError) as exc,
        ):
            mock_sandbox.start_agent_server(repository=None, task_id="task-1", run_id="run-1")

        assert exc.value.__cause__ is launch_timeout
        assert "never reported hasSession=true" in exc.value.context["failure_reason"]
        capture_exception.assert_called_once()
        assert "never reported hasSession=true" in str(capture_exception.call_args.args[0])
        assert exc.value.context["timeout_seconds"] == 30 + health_check_timeout_seconds(
            AGENT_SERVER_HEALTH_MAX_ATTEMPTS
        )

    def test_start_agent_server_success_without_domains_skips_agentsh(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        with patch.object(mock_sandbox, "_prepare_agent_server_launch") as mock_setup:
            mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
                mode="background",
            )

        mock_setup.assert_not_called()
        command = _agent_server_launch_command(mock_sandbox.execute)
        import shlex

        assert f"--port {AGENT_SERVER_PORT}" in command
        assert f"--repositoryPath {shlex.quote('/tmp/workspace/repos/posthog/posthog')}" in command
        assert f"--taskId {shlex.quote('task-123')}" in command
        assert f"--runId {shlex.quote('run-456')}" in command
        assert f"POSTHOG_SANDBOX_ID={shlex.quote(mock_sandbox.id)}" in command
        assert "POSTHOG_AGENT_STATE_DIR=/tmp/workspace/.posthog/agent-state" in command
        assert "--sandboxId" not in command
        assert f"--mode {shlex.quote('background')}" in command
        assert "--createPr true" in command
        assert "agentsh exec" not in command
        assert "nohup" in command
        assert "export POSTHOG_AGENT_LAUNCH_STARTED_AT_MS=$(date +%s%3N)" in command

    def test_start_agent_server_clears_bundled_skills_before_launch(self, mock_sandbox: Any) -> None:
        mock_sandbox.config = SandboxConfig(
            name="test-sandbox",
            environment_variables={ENV_DISABLE_BUNDLED_SKILLS: "1"},
        )
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            wait_for_health=False,
        )

        commands = [_decoded_command(call.args[0]) for call in mock_sandbox.execute.call_args_list]
        clear_index = next(
            index for index, command in enumerate(commands) if "rm -rf" in command and "skills" in command
        )
        launch_index = next(
            index for index, command in enumerate(commands) if "./node_modules/.bin/agent-server" in command
        )
        assert clear_index < launch_index

    def test_start_agent_server_clears_bundled_skills_even_when_the_server_is_already_healthy(
        self, mock_sandbox: Any
    ) -> None:
        # Images that boot the agent server take the no-relaunch shortcut; the clear must still run.
        mock_sandbox.config = SandboxConfig(
            name="test-sandbox",
            environment_variables={ENV_DISABLE_BUNDLED_SKILLS: "1"},
        )
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(reused=True), stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            wait_for_health=False,
        )

        commands = [_decoded_command(call.args[0]) for call in mock_sandbox.execute.call_args_list]
        assert any("rm -rf" in command and "skills" in command for command in commands)
        assert not any("./node_modules/.bin/agent-server" in command for command in commands)

    def test_start_agent_server_waits_for_repository_before_launch(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            repo_ready_file="/tmp/workspace/.repo-ready",
            wait_for_health=False,
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        barrier = command.index("while [ ! -f /tmp/workspace/.repo-ready ]; do sleep 0.1; done")
        marker = command.index("export POSTHOG_AGENT_LAUNCH_STARTED_AT_MS=$(date +%s%3N)")
        process = command.index("exec /usr/bin/python3 -I /opt/posthog/task-filesystem.py enter -- env", marker)
        assert barrier < marker < process
        assert "--repoReadyFile /tmp/workspace/.repo-ready" in command

    def test_start_agent_server_launches_before_repository_when_supported(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(), stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            repo_ready_file="/tmp/workspace/.repo-ready",
            wait_for_health=False,
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        assert "while [ ! -f" not in command
        assert "export POSTHOG_AGENT_LAUNCH_STARTED_AT_MS=$(date +%s%3N) &&" in command
        assert "--repoReadyFile /tmp/workspace/.repo-ready" in command

    def test_start_agent_server_wraps_with_agentsh_when_domains_provided(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        with patch.object(mock_sandbox, "_prepare_agent_server_launch") as mock_setup_agentsh:
            mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
                mode="background",
                allowed_domains=["example.com"],
            )

        mock_setup_agentsh.assert_not_called()
        command = _agent_server_launch_command(mock_sandbox.execute)
        assert "--createPr true" in command
        assert "agentsh exec --client-timeout 2h --timeout 2h" in command
        assert "bash /tmp/agentsh-bash-env.sh" in command
        assert "/tmp/agentsh-env-wrapper.sh" in command
        assert "./node_modules/.bin/agent-server" in command
        assert "export POSTHOG_AGENT_LAUNCH_STARTED_AT_MS=$(date +%s%3N)" in command

    def test_start_agent_server_wraps_with_agentsh_when_domains_empty(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        with patch.object(mock_sandbox, "_prepare_agent_server_launch") as mock_setup_agentsh:
            mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
                mode="background",
                allowed_domains=[],
            )

        mock_setup_agentsh.assert_not_called()
        command = _agent_server_launch_command(mock_sandbox.execute)
        assert "--allowedDomains" not in command
        assert "agentsh exec --client-timeout 2h --timeout 2h" in command
        assert "bash /tmp/agentsh-bash-env.sh" in command

    @pytest.mark.parametrize(
        ("create_pr", "expected_flag"),
        [
            (True, "--createPr true"),
            (False, "--createPr false"),
        ],
    )
    def test_start_agent_server_passes_create_pr_flag(self, mock_sandbox: Any, create_pr: bool, expected_flag: str):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        with patch.object(mock_sandbox, "_prepare_agent_server_launch"):
            mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
                mode="background",
                create_pr=create_pr,
            )

        command = _agent_server_launch_command(mock_sandbox.execute)
        assert expected_flag in command

    def test_start_agent_server_includes_runtime_environment_variables(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(), stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            agent_runtime="pi",
            runtime_adapter="codex",
            provider="openai",
            model="gpt-5.3-codex",
            reasoning_effort="high",
            service_tier="flex",
            context_window="1m",
            fast_mode=True,
            initial_permission_mode="plan",
            event_ingest_token="ingest-token",
            event_ingest_url="https://agent-proxy.example.com",
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        assert "POSTHOG_AGENT_RUNTIME=pi" in command
        assert "POSTHOG_CODE_RUNTIME_ADAPTER=codex" in command
        assert "POSTHOG_CODE_PROVIDER=openai" in command
        assert "POSTHOG_CODE_MODEL=gpt-5.3-codex" in command
        assert "POSTHOG_CODE_REASONING_EFFORT=high" in command
        assert "POSTHOG_CODE_SERVICE_TIER=flex" in command
        assert "POSTHOG_CODE_CONTEXT_WINDOW=1m" in command
        assert "POSTHOG_CODE_FAST_MODE=true" in command
        assert "POSTHOG_CODE_INITIAL_PERMISSION_MODE=plan" in command
        assert "POSTHOG_TASK_RUN_EVENT_INGEST_TOKEN=ingest-token" in command
        # Modal sandboxes reach the proxy by its real URL, no Docker-host rewrite.
        assert "POSTHOG_TASK_RUN_EVENT_INGEST_URL=https://agent-proxy.example.com" in command
        assert "POSTHOG_RTK=1" in command

    @pytest.mark.parametrize(
        "vm_runtime, sandbox_runtime, expected_env",
        [
            (True, None, "POSTHOG_SANDBOX_RUNTIME=vm"),
            (False, None, "POSTHOG_SANDBOX_RUNTIME=gvisor"),
            (False, "vm", "POSTHOG_SANDBOX_RUNTIME=vm"),
        ],
        ids=["vm_config", "gvisor_config", "explicit_runtime_wins_over_config"],
    )
    def test_start_agent_server_sandbox_runtime_env(
        self, mock_sandbox: Any, vm_runtime: bool, sandbox_runtime: str | None, expected_env: str
    ):
        mock_sandbox.config = SandboxConfig(name="test-sandbox", vm_runtime=vm_runtime)
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(), stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository=None, task_id="task-123", run_id="run-456", sandbox_runtime=sandbox_runtime
        )

        assert expected_env in _agent_server_launch_command(mock_sandbox.execute)

    @pytest.mark.parametrize(
        "enabled, preflight_extra, expect_install, expect_start",
        [
            (True, "", False, True),
            (True, MEMORY_WATCHDOG_MISSING_MARKER, True, True),
            (False, MEMORY_WATCHDOG_MISSING_MARKER, False, False),
        ],
    )
    def test_start_agent_server_memory_watchdog(
        self, mock_sandbox: Any, enabled: bool, preflight_extra: str, expect_install: bool, expect_start: bool
    ):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(
                stdout=f"{_preflight_stdout()}\n{preflight_extra}", stderr="", exit_code=0, error=None
            ),
        )
        mock_sandbox.write_file = MagicMock(return_value=ExecutionResult(stdout="", stderr="", exit_code=0))

        with override_settings(TASKS_SANDBOX_MEMORY_WATCHDOG_ENABLED=enabled):
            mock_sandbox.start_agent_server(repository=None, task_id="task-123", run_id="run-456")

        written_paths = [call.args[0] for call in mock_sandbox.write_file.call_args_list]
        assert (MEMORY_WATCHDOG_PATH in written_paths) is expect_install
        assert (
            build_memory_watchdog_start_command() in _agent_server_launch_command(mock_sandbox.execute)
        ) is expect_start

    @pytest.mark.parametrize(
        "fast_mode, expected_env",
        [
            (False, "POSTHOG_CODE_FAST_MODE=false"),
            (None, None),
        ],
    )
    def test_start_agent_server_fast_mode_env(self, mock_sandbox: Any, fast_mode, expected_env):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            fast_mode=fast_mode,
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        if expected_env is not None:
            assert expected_env in command
        else:
            assert "POSTHOG_CODE_FAST_MODE" not in command

    @pytest.mark.parametrize(
        "toggles, expected_env",
        [
            ({"rtk_enabled": True}, "POSTHOG_RTK=1"),
            ({"rtk_enabled": False}, "POSTHOG_RTK=0"),
            ({"benjamin_enabled": True}, "POSTHOG_BENJAMIN=1"),
            ({"benjamin_enabled": False}, "POSTHOG_BENJAMIN=0"),
            ({}, "POSTHOG_BENJAMIN=0"),
            ({"pi_acp_conversation": True}, "POSTHOG_PI_CONVERSATION_FORMAT=acp"),
            ({}, "POSTHOG_PI_CONVERSATION_FORMAT=pi"),
        ],
    )
    def test_start_agent_server_toggle_env(self, mock_sandbox: Any, toggles, expected_env):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            **toggles,
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        assert expected_env in command

    @pytest.mark.parametrize(
        "claude_model_access, subscription_flag",
        [
            ("own-subscription", True),
            ("posthog-gateway", False),
            (None, False),
        ],
    )
    def test_start_agent_server_claude_subscription_flag(
        self, mock_sandbox: Any, claude_model_access, subscription_flag
    ):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            claude_model_access=claude_model_access,
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        assert (" --claudeSubscription" in command) is subscription_flag

    @pytest.mark.parametrize(
        "event_ingest_url, debug, expected_env_value",
        [
            (None, False, "true"),
            ("https://agent-proxy.example.com", False, "true"),
            (None, True, "false"),
            ("http://localhost:8003", True, "true"),
        ],
    )
    def test_start_agent_server_keep_stream_open_env(
        self, mock_sandbox: Any, event_ingest_url, debug, expected_env_value, settings
    ):
        settings.DEBUG = debug
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None),
        )

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
            event_ingest_url=event_ingest_url,
        )

        command = _agent_server_launch_command(mock_sandbox.execute)
        assert f"POSTHOG_TASK_RUN_EVENT_INGEST_KEEP_STREAM_OPEN={expected_env_value}" in command

    def test_start_agent_server_raises_when_not_running(self, mock_sandbox: Any):
        mock_sandbox._sandbox.poll.return_value = 0

        with pytest.raises(RuntimeError, match="Sandbox not in running state"):
            mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
            )

    def test_start_agent_server_raises_on_start_failure(self, mock_sandbox: Any):
        mock_sandbox.write_file = MagicMock(
            return_value=ExecutionResult(stdout="", stderr="", exit_code=0, error=None),
        )

        def execute(command: str, timeout_seconds: int | None = None) -> ExecutionResult:
            if ENV_DISABLE_BUNDLED_SKILLS in command or _is_preflight_command(command):
                return ExecutionResult(stdout="", stderr="", exit_code=0, error=None)
            return ExecutionResult(stdout="", stderr="npx: command not found", exit_code=127, error=None)

        mock_sandbox.execute = MagicMock(side_effect=execute)

        with patch.object(mock_sandbox, "_prepare_agent_server_launch"):
            with pytest.raises(SandboxExecutionError, match="Agent-server failed to start"):
                mock_sandbox.start_agent_server(
                    repository="posthog/posthog",
                    task_id="task-123",
                    run_id="run-456",
                )

    @pytest.mark.parametrize("structured", [False, True])
    def test_start_agent_server_raises_on_health_check_failure(self, mock_sandbox: Any, structured: bool):
        payload = (
            json.dumps(
                {
                    "hasSession": False,
                    "readiness": "failed",
                    "runId": "run-456",
                    "startupFailure": {
                        "provider": "claude",
                        "phase": "sdk_initialization",
                        "reason": "proxy_invalid",
                        "retryability": "requires_action",
                    },
                }
            )
            + "\n"
            if structured
            else ""
        )

        def execute(command: str, timeout_seconds: int | None = None) -> ExecutionResult:
            if "./node_modules/.bin/agent-server" in command:
                return ExecutionResult(stdout=payload + "__posthog_agent_health_ms=120000", stderr="", exit_code=1)
            return ExecutionResult(stdout="", stderr="", exit_code=0)

        mock_sandbox.execute = MagicMock(side_effect=execute)
        with patch.object(mock_sandbox, "_diagnose_startup_failure", return_value={"failure_reason": "not ready"}):
            with pytest.raises(AgentServerStartupError if structured else SandboxExecutionError) as error:
                mock_sandbox.start_agent_server(
                    repository="posthog/posthog",
                    task_id="task-123",
                    run_id="run-456",
                )

        assert error.value.context["health_poll_ms"] == 120000
        assert isinstance(error.value.context["start_and_health_ms"], int)
        assert mock_sandbox.supports_combined_agent_server_start_and_health() is True

    @pytest.mark.parametrize(
        "exit_code, stdout, expected",
        [
            (0, "ok:3", True),
            (1, "", False),
            (1, "claude_credential_unavailable", None),
            (1, "codex_credential_unavailable", None),
        ],
    )
    def test_wait_for_health_check(self, mock_sandbox: Any, exit_code, stdout, expected):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=stdout, stderr="", exit_code=exit_code, error=None),
        )
        if expected is None:
            with pytest.raises(ProcessTaskFatalError) as error:
                mock_sandbox._wait_for_health_check()
            assert error.value.non_retryable
            assert not is_expected_activity_failure(error.value)
        else:
            assert mock_sandbox._wait_for_health_check() is expected
        assert mock_sandbox.execute.call_count == 1

    def test_start_agent_server_skips_relaunch_when_already_healthy(self, mock_sandbox: Any):
        before_launch = MagicMock()
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(reused=True), stderr="", exit_code=0, error=None)
        )

        with (
            patch.object(mock_sandbox, "_agentsh_daemon_is_healthy", return_value=True),
            patch.object(mock_sandbox, "wait_for_agent_server_ready") as wait_for_ready,
            patch.object(mock_sandbox, "_free_agent_server_port") as mock_free,
        ):
            health_ms = mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
                mode="background",
                allowed_domains=["example.com"],
                before_launch=before_launch,
            )

        assert health_ms == 0
        before_launch.assert_not_called()
        wait_for_ready.assert_not_called()
        mock_free.assert_not_called()
        commands = [call.args[0] for call in mock_sandbox.execute.call_args_list]
        # Bundled-skills clear, then refreshed bash-env and gh-guard files before reuse is accepted.
        preflight_index = next(index for index, command in enumerate(commands) if _is_preflight_command(command))
        preflight = _decoded_command(commands[preflight_index])
        probe_start = preflight.index(AGENT_SERVER_PREFLIGHT_CAPABILITY_PREFIX)
        assert preflight.index("task-filesystem.py enter -- /bin/bash -c") < probe_start
        assert preflight.index("/tmp/agentsh-bash-env.sh") < probe_start
        assert preflight.index("/opt/posthog/bin/gh") < probe_start

    @pytest.mark.parametrize(
        ("exit_code", "stderr", "expected_error"),
        [
            (
                AGENT_SERVER_PREFLIGHT_CREDENTIAL_EXIT_CODE,
                "__posthog_launch_preparation_failed=preflight\n",
                ProcessTaskFatalError,
            ),
            (1, "__posthog_launch_preparation_failed=bundled_skills\n", RuntimeError),
            (1, "__posthog_launch_preparation_failed=preflight\n", SandboxExecutionError),
        ],
    )
    def test_start_agent_server_maps_combined_preparation_failures(
        self, mock_sandbox: Any, exit_code: int, stderr: str, expected_error: type[Exception]
    ) -> None:
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout="", stderr=stderr, exit_code=exit_code, error=None)
        )

        with pytest.raises(expected_error) as raised:
            mock_sandbox.start_agent_server(repository=None, task_id="task-123", run_id="run-456")

        assert type(raised.value) is expected_error
        assert not is_expected_activity_failure(raised.value)

    @pytest.mark.parametrize(("domain_count", "uploads_script"), [(1, False), (400, True)])
    def test_start_agent_server_uploads_launch_script_above_modal_command_limit(
        self, mock_sandbox: Any, domain_count: int, uploads_script: bool
    ) -> None:
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(), stderr="", exit_code=0, error=None)
        )
        mock_sandbox.write_file = MagicMock(return_value=ExecutionResult(stdout="", stderr="", exit_code=0))
        domains = [f"*.service-{index}-{'x' * 120}.example.com" for index in range(domain_count)]

        mock_sandbox.start_agent_server(
            repository=None, task_id="task-123", run_id="run-456", wait_for_health=False, allowed_domains=domains
        )

        preparation = next(
            call.args[0]
            for call in mock_sandbox.execute.call_args_list
            if "posthog-launch-preparation-" in call.args[0]
        )
        assert preparation.startswith("bash /tmp/posthog-launch-preparation-") is uploads_script

    def test_start_agent_server_relaunches_when_agentsh_is_unhealthy(self, mock_sandbox: Any):
        def execute(command: str, timeout_seconds: int | None = None) -> ExecutionResult:
            if _is_preflight_command(command):
                return ExecutionResult(stdout=_preflight_stdout(reused=True), stderr="", exit_code=0, error=None)
            return ExecutionResult(stdout="ok:1", stderr="", exit_code=0, error=None)

        mock_sandbox.execute = MagicMock(side_effect=execute)

        with (
            patch.object(mock_sandbox, "_agentsh_daemon_is_healthy", side_effect=[False, True]),
            patch.object(mock_sandbox, "_prepare_agent_server_launch") as mock_setup_agentsh,
            patch.object(mock_sandbox, "wait_for_agent_server_ready") as wait_for_ready,
            patch.object(mock_sandbox, "_free_agent_server_port") as mock_free,
        ):
            mock_sandbox.start_agent_server(
                repository="posthog/posthog",
                task_id="task-123",
                run_id="run-456",
                mode="background",
                allowed_domains=["example.com"],
            )

        mock_free.assert_called_once_with()
        mock_setup_agentsh.assert_called_once_with(["example.com"])
        wait_for_ready.assert_not_called()
        assert "./node_modules/.bin/agent-server" in _agent_server_launch_command(mock_sandbox.execute)

    @pytest.mark.parametrize(
        "marker, message",
        [
            ("claude_credential_unavailable", CLAUDE_CREDENTIAL_UNAVAILABLE_MESSAGE),
            ("codex_credential_unavailable", CODEX_CREDENTIAL_UNAVAILABLE_MESSAGE),
        ],
    )
    @pytest.mark.parametrize("health_poll", ["unhealthy", "timed_out"])
    def test_wait_for_agent_server_ready_fails_fast_when_credential_never_arrived(
        self, mock_sandbox: Any, marker: str, message: str, health_poll: str
    ) -> None:
        diagnostics = {
            "log": f"[AgentServer] [warn] {marker}\n[AgentServer] [error] Fatal agent-server error; marking run failed",
            "failure_reason": "agent server alive but never reported hasSession=true",
        }
        poll_timeout = SandboxTimeoutError(
            "Execution timed out", {"sandbox_id": mock_sandbox.id}, cause=TimeoutError(), capture=False
        )
        with (
            patch.object(
                mock_sandbox,
                "_wait_for_health_check",
                return_value=False,
                side_effect=poll_timeout if health_poll == "timed_out" else None,
            ),
            patch.object(mock_sandbox, "_diagnose_startup_failure", return_value=diagnostics),
            patch("products.tasks.backend.exceptions.capture_exception") as capture_exception,
            pytest.raises(ProcessTaskFatalError, match=message) as error,
        ):
            mock_sandbox.wait_for_agent_server_ready(claude_model_access="own-subscription")

        assert error.value.non_retryable
        assert not is_expected_activity_failure(error.value)
        capture_exception.assert_not_called()

    def test_wait_for_agent_server_ready_rejects_unhealthy_agentsh(self, mock_sandbox: Any):
        with (
            patch.object(mock_sandbox, "_wait_for_health_check", return_value=True),
            patch.object(mock_sandbox, "_agentsh_daemon_is_healthy", return_value=False),
        ):
            with pytest.raises(SandboxExecutionError, match="Failed to verify agentsh network enforcement"):
                mock_sandbox.wait_for_agent_server_ready(["example.com"])

    def test_start_agent_server_frees_port_before_relaunch(self, mock_sandbox: Any):
        def execute(command: str, timeout_seconds: int | None = None) -> ExecutionResult:
            if "./node_modules/.bin/agent-server" in command:
                return ExecutionResult(stdout="ok:1\n__posthog_agent_health_ms=250", stderr="", exit_code=0)
            return ExecutionResult(stdout="", stderr="", exit_code=0)

        mock_sandbox.execute = MagicMock(side_effect=execute)

        health_ms = mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            mode="background",
        )

        commands = [call.args[0] for call in mock_sandbox.execute.call_args_list]
        preflight = next(command for command in commands if _is_preflight_command(command))
        assert "xargs kill -KILL" in _decoded_command(preflight)
        assert commands.index(preflight) < commands.index(_agent_server_launch_command(mock_sandbox.execute))
        command = _agent_server_launch_command(mock_sandbox.execute)
        assert health_ms == 250
        assert "nohup" in command
        assert "http://localhost:8080/health" in command

    def test_start_agent_server_separates_task_cleanup_from_provider_preflight(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(
            return_value=ExecutionResult(stdout=_preflight_stdout(), stderr="", exit_code=0, error=None)
        )
        mock_sandbox.write_file = MagicMock(return_value=ExecutionResult(stdout="", stderr="", exit_code=0))

        mock_sandbox.start_agent_server(
            repository="posthog/posthog",
            task_id="task-123",
            run_id="run-456",
            wait_for_health=False,
        )

        commands = [call.args[0] for call in mock_sandbox.execute.call_args_list]
        launch_index = commands.index(_agent_server_launch_command(mock_sandbox.execute))
        assert launch_index == 1
        assert _is_preflight_command(commands[0])
        task_cleanup = next(
            line
            for line in _decoded_command(commands[0]).splitlines()
            if "task-filesystem.py enter -- /bin/bash" in line
        )
        assert ENV_DISABLE_BUNDLED_SKILLS in task_cleanup
        assert "curl" not in task_cleanup

    def test_create_snapshot_waits_for_container_before_snapshot(self, mock_sandbox: Any) -> None:
        events: list[str] = []
        exec_process = MagicMock()
        exec_process.wait.side_effect = lambda: events.append("wait")
        image = MagicMock()
        image.object_id = "snapshot-123"

        def snapshot_filesystem(timeout: int = 55, ttl: Any = None) -> Any:
            events.append("snapshot")
            return image

        mock_sandbox._sandbox.exec.return_value = exec_process
        mock_sandbox._sandbox.snapshot_filesystem.side_effect = snapshot_filesystem

        result = mock_sandbox.create_snapshot()

        assert result == "snapshot-123"
        mock_sandbox._sandbox.exec.assert_called_once_with("true", timeout=30)
        exec_process.wait.assert_called_once_with()
        mock_sandbox._sandbox.snapshot_filesystem.assert_called_once_with(
            timeout=FILESYSTEM_SNAPSHOT_TIMEOUT_SECONDS, ttl=None
        )
        assert events == ["wait", "snapshot"]

    def test_create_snapshot_per_call_timeout_reaches_modal(self, mock_sandbox: Any) -> None:
        # The resume path passes a timeout tighter than its 5-minute activity budget —
        # dropping the threading would revert it to the 8-minute default, which Temporal
        # kills before Modal's classified timeout can fire.
        mock_sandbox._sandbox.exec.return_value = MagicMock()
        mock_sandbox._sandbox.snapshot_filesystem.return_value = MagicMock(object_id="snapshot-456")

        result = mock_sandbox.create_snapshot(timeout_seconds=240)

        assert result == "snapshot-456"
        mock_sandbox._sandbox.snapshot_filesystem.assert_called_once_with(timeout=240, ttl=None)

    def _trigger_snapshot(self, mock_sandbox: Any, snapshot_method: str, error: Exception) -> None:
        mock_sandbox._sandbox.snapshot_directory.side_effect = error
        mock_sandbox._sandbox.snapshot_filesystem.side_effect = error
        if snapshot_method == "create_directory_snapshot":
            mock_sandbox.create_directory_snapshot(DEFAULT_SANDBOX_WORKING_DIR, ttl_seconds=3600)
        else:
            mock_sandbox.create_snapshot()

    @pytest.mark.parametrize("snapshot_method", ["create_directory_snapshot", "create_snapshot"])
    def test_snapshot_over_file_cap_raises_classified_error(self, mock_sandbox: Any, snapshot_method: str) -> None:
        # Modal's 1M-file cap is permanent, not transient: it must surface as the classified,
        # non-retryable error rather than a generic captured SnapshotCreationError.
        cap_error = ModalResourceExhaustedError("filesystem snapshot contains more than 1000000 files")

        with pytest.raises(SnapshotFileLimitExceededError) as exc:
            self._trigger_snapshot(mock_sandbox, snapshot_method, cap_error)

        assert exc.value.non_retryable is True

    @pytest.mark.parametrize("snapshot_method", ["create_directory_snapshot", "create_snapshot"])
    def test_generic_resource_exhausted_is_transient_not_file_cap(
        self, mock_sandbox: Any, snapshot_method: str
    ) -> None:
        # A generic quota/rate-limit RESOURCE_EXHAUSTED must stay retryable, not be misclassified
        # as the permanent file-count cap.
        quota_error = ModalResourceExhaustedError("resource quota exceeded, please try again later")

        with pytest.raises(SnapshotTimeoutError):
            self._trigger_snapshot(mock_sandbox, snapshot_method, quota_error)

    def test_prune_snapshot_heavy_dirs_targets_reproducible_trees(self, mock_sandbox: Any) -> None:
        with patch.object(ModalSandbox, "execute") as execute:
            mock_sandbox.prune_snapshot_heavy_dirs(DEFAULT_SANDBOX_WORKING_DIR)

        prune_command = execute.call_args_list[0].args[0]
        assert "node_modules" in prune_command
        assert ".venv" in prune_command
        assert DEFAULT_SANDBOX_WORKING_DIR in prune_command

    def test_prune_snapshot_heavy_dirs_is_best_effort(self, mock_sandbox: Any) -> None:
        # A failed or timed-out prune must not raise — the caller decides what to do next.
        with patch.object(
            ModalSandbox, "execute", side_effect=SandboxExecutionError("prune timed out", {}, cause=RuntimeError())
        ):
            mock_sandbox.prune_snapshot_heavy_dirs(DEFAULT_SANDBOX_WORKING_DIR)


class TestModalSandboxProvisionDiagnostics:
    @pytest.mark.parametrize(
        "output,expected_summary_lines,expected_excerpt,raw_excerpt_should_be_none",
        [
            (" \n\t ", [], None, True),
            (
                "\n".join(
                    [
                        "\x1b[32mApr 09 15:40:06 Building image im-123\x1b[0m",
                        "\x1b[34m=> Step 0: FROM ubuntu:24.04\x1b[0m",
                        "Copying config sha256:abc",
                        "Copied image in 1.60s",
                    ]
                ),
                [
                    "Apr 09 15:40:06 Building image im-123",
                    "=> Step 0: FROM ubuntu:24.04",
                    "Copied image in 1.60s",
                ],
                "Copying config sha256:abc",
                False,
            ),
            (
                "\n".join(
                    [
                        "=> Step 3: RUN apt-get update && apt-get install -y curl",
                        "=> Step 3: RUN apt-get update && apt-get install -y curl",
                    ]
                ),
                ["=> Step 3: RUN apt-get update && apt-get install -y curl"],
                "=> Step 3: RUN apt-get update && apt-get install -y curl",
                False,
            ),
        ],
    )
    def test_summarizes_modal_build_output(
        self,
        output: str,
        expected_summary_lines: list[str],
        expected_excerpt: str | None,
        raw_excerpt_should_be_none: bool,
    ):
        diagnostics = summarize_modal_output(output)

        assert diagnostics.summary_lines == expected_summary_lines
        if raw_excerpt_should_be_none:
            assert diagnostics.raw_excerpt is None
        else:
            assert diagnostics.raw_excerpt is not None
            assert expected_excerpt is not None
            assert expected_excerpt in diagnostics.raw_excerpt

    def test_truncates_long_modal_build_output_excerpt(self):
        output = "\n".join(f"line {index}" for index in range(MAX_PROVISION_LOG_EXCERPT_LINES + 5))

        diagnostics = summarize_modal_output(output)

        assert diagnostics.summary_lines == []
        assert diagnostics.raw_excerpt is not None
        assert diagnostics.raw_excerpt.endswith("\n... (truncated)")
        assert f"line {MAX_PROVISION_LOG_EXCERPT_LINES}" not in diagnostics.raw_excerpt


class TestModalSandboxCommandEscaping:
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
        import shlex

        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._sandbox = MagicMock()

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
        "shallow,blobless,baked_repo_clone,expected_in_command,not_expected_in_command",
        [
            (True, False, False, "--depth 1", "--filter=blob:"),
            (False, False, False, "--filter=blob:limit=128k", "--filter=blob:none"),
            (False, True, False, "--filter=blob:none", "--filter=blob:limit=128k"),
            (True, False, False, "git checkout -q -f", "/posthog/posthog/.git ]"),
            (True, False, False, "git checkout -q -f", "checkout.workers"),
            (True, False, True, "git -c checkout.workers=0 checkout -q -f;", None),
            (False, False, True, "--filter=blob:limit=128k", "/posthog/posthog/.git ]"),
        ],
    )
    def test_clone_repository_shallow_flag(
        self, shallow, blobless, baked_repo_clone, expected_in_command, not_expected_in_command
    ):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._sandbox = MagicMock()

        with patch.object(sandbox, "is_running", return_value=True):
            with patch.object(sandbox, "execute") as mock_execute:
                sandbox.clone_repository(
                    "PostHog/posthog",
                    github_token="test-token",
                    shallow=shallow,
                    blobless=blobless,
                    baked_repo_clone=baked_repo_clone,
                )
                command = mock_execute.call_args[0][0]

                assert expected_in_command in command
                if not_expected_in_command:
                    assert not_expected_in_command not in command

    @pytest.mark.parametrize(
        "stdout,expected",
        [
            (
                "clone_phases_ms mode=baked fetch=6012 checkout=640\n",
                ClonePhases(mode="baked", fetch_ms=6012, checkout_ms=640),
            ),
            (
                "Cloning into 'posthog'...\nclone_phases_ms mode=fallback fetch=9100 checkout=1500",
                ClonePhases(mode="fallback", fetch_ms=9100, checkout_ms=1500),
            ),
            ("", None),
        ],
    )
    def test_parse_clone_phases(self, stdout, expected):
        assert parse_clone_phases(stdout) == expected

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

        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._sandbox = MagicMock()
        sandbox._sandbox_url = None

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "_prepare_agent_server_launch"),
            patch.object(sandbox, "execute") as mock_execute,
            patch.object(sandbox, "_wait_for_health_check", return_value=True),
        ):
            mock_execute.return_value = ExecutionResult(stdout="", stderr="", exit_code=0)
            sandbox.start_agent_server(repository, task_id, run_id, mode)

            command = _agent_server_launch_command(mock_execute)

            org, repo = repository.lower().split("/")
            repo_path = f"/tmp/workspace/repos/{org}/{repo}"

            assert shlex.quote(repo_path) in command
            assert shlex.quote(task_id) in command
            assert shlex.quote(run_id) in command
            assert shlex.quote(mode) in command


class TestModalSandboxResourceUsage:
    def test_reads_cgroup_cpu_usage(self):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-usage"
        sandbox.config = SandboxConfig(name="usage")
        sandbox._sandbox = MagicMock()
        sandbox._sandbox.filesystem.read_text.return_value = "usage_usec 12345678\nuser_usec 10000000\n"

        assert sandbox.read_cpu_usage_usec() == 12_345_678

        sandbox._sandbox.filesystem.read_text.assert_called_once_with("/sys/fs/cgroup/cpu.stat")

    def test_reads_cgroup_v1_cpu_usage(self):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-usage"
        sandbox.config = SandboxConfig(name="usage")
        sandbox._sandbox = MagicMock()
        sandbox._sandbox.filesystem.read_text.side_effect = [FileNotFoundError, "12345678000\n"]

        assert sandbox.read_cpu_usage_usec() == 12_345_678

    def test_returns_none_when_cpu_usage_is_unavailable(self):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-usage"
        sandbox.config = SandboxConfig(name="usage")
        sandbox._sandbox = MagicMock()
        sandbox._sandbox.filesystem.read_text.side_effect = FileNotFoundError

        assert sandbox.read_cpu_usage_usec() is None

    def test_reads_current_billed_cpu_usage(self, monkeypatch):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-usage"
        sandbox.config = SandboxConfig(name="usage", vm_runtime=True, burstable_resources=True)
        sandbox._sandbox = MagicMock()
        sandbox._sandbox.filesystem.read_text.side_effect = [
            "2000000 1000000 1000000000",
            "usage_usec 2500000\n",
        ]
        monkeypatch.setattr("products.tasks.backend.logic.services.modal_sandbox.time.time_ns", lambda: 3000000000)

        assert sandbox.read_billed_cpu_usage_usec() == 3_500_000

    @parameterized.expand(
        [(True, "0.5"), (False, "4.0")],
    )
    def test_starts_cpu_billing_sampler(self, burstable_resources: bool, expected_request: str):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-usage"
        sandbox.config = SandboxConfig(
            name="usage", cpu_cores=4, vm_runtime=True, burstable_resources=burstable_resources
        )
        with patch.object(
            sandbox, "execute", return_value=ExecutionResult(stdout="", stderr="", exit_code=0)
        ) as execute:
            assert sandbox.start_cpu_billing_sampler() is True
        command = execute.call_args.args[0]
        assert CPU_BILLING_STATE_PATH in command
        assert CPU_BILLING_SAMPLER_PATH in command
        assert expected_request in command

    def test_reads_current_billed_cpu_usage_with_fixed_cpu_floor(self, monkeypatch):
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-usage"
        sandbox.config = SandboxConfig(name="usage", cpu_cores=4, burstable_resources=False)
        sandbox._sandbox = MagicMock()
        sandbox._sandbox.filesystem.read_text.side_effect = [
            "2000000 1000000 1000000000",
            "usage_usec 1500000\n",
        ]
        monkeypatch.setattr("products.tasks.backend.logic.services.modal_sandbox.time.time_ns", lambda: 3000000000)

        assert sandbox.read_billed_cpu_usage_usec() == 10_000_000


class TestModalSandboxAgentServerStartupHelpers:
    def _make_sandbox(self) -> Any:
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-123"
        sandbox.config = SandboxConfig(name="test")
        sandbox._sandbox = MagicMock()
        return sandbox

    @pytest.mark.parametrize(
        "poll_result,status,expected_status,expected_reason",
        [
            (None, api_pb2.GenericResult.GENERIC_STATUS_UNSPECIFIED, "running", None),
            (RuntimeError("provider unavailable"), api_pb2.GenericResult.GENERIC_STATUS_UNSPECIFIED, "unknown", None),
            (
                RuntimeError("provider unavailable"),
                api_pb2.GenericResult.GENERIC_STATUS_TERMINATED,
                "terminated",
                "terminated unexpectedly",
            ),
            (
                137,
                api_pb2.GenericResult.GENERIC_STATUS_MEMORY_MANAGER_EVICTION,
                "memory_manager_eviction",
                "its host ran low on memory",
            ),
            (137, api_pb2.GenericResult.GENERIC_STATUS_KERNEL_OOM_KILL, "kernel_oom_kill", "ran out of memory"),
            (137, api_pb2.GenericResult.GENERIC_STATUS_TERMINATED, "terminated", "terminated unexpectedly"),
            (137, 999, "terminated", "exited with code 137"),
            (0, api_pb2.GenericResult.GENERIC_STATUS_IDLE_TIMEOUT, "idle_timeout", "exited with code 0"),
        ],
    )
    def test_exit_status_and_reason_read_modal_generic_status(
        self,
        poll_result: int | Exception | None,
        status: "api_pb2.GenericResult.GenericStatus.ValueType",
        expected_status: str,
        expected_reason: str | None,
    ) -> None:
        sandbox = self._make_sandbox()
        response = api_pb2.SandboxWaitResponse(
            result=api_pb2.GenericResult(status=status, exitcode=poll_result if isinstance(poll_result, int) else 0)
        )
        fake_client = MagicMock(_stub=MagicMock(SandboxWaitV2=AsyncMock(return_value=response)))
        sandbox._sandbox = ModalSandboxHandle.from_id(
            "sb-01AAAAAAAAAAAAAAAAAAAAAAAA",
            client=ModalClient("https://example.com", api_pb2.CLIENT_TYPE_CLIENT, None),
        )
        with (
            patch(
                "modal.sandbox._impl_v2.SandboxImplV2._get_client",
                new_callable=AsyncMock,
                return_value=fake_client,
            ),
            patch(
                "modal.sandbox._impl_v2.SandboxImplV2._metadata",
                new_callable=AsyncMock,
                return_value=[],
            ),
        ):
            sandbox._sandbox.poll()
        with patch.object(sandbox._sandbox, "poll") as poll:
            if isinstance(poll_result, Exception):
                poll.side_effect = poll_result
            else:
                poll.return_value = poll_result

            assert sandbox.exit_status() == expected_status
            assert sandbox.exit_reason() == expected_reason

    def test_free_agent_server_port_terminates_existing_process(self):
        sandbox = self._make_sandbox()
        sandbox.execute = MagicMock(return_value=ExecutionResult(stdout="", stderr="", exit_code=0, error=None))

        sandbox._free_agent_server_port()

        command = sandbox.execute.call_args_list[0][0][0]
        assert "xargs kill -TERM" in command
        assert "xargs kill -KILL" in command


class TestStartupFailureDiagnostics:
    def _sandbox(self) -> Any:
        sandbox = ModalSandbox.__new__(ModalSandbox)
        sandbox.id = "sb-diag"
        sandbox.config = SandboxConfig(name="t")
        sandbox._sandbox = MagicMock()
        return sandbox

    def test_reports_termination_when_sandbox_gone(self):
        sandbox = self._sandbox()
        sandbox._sandbox.poll.return_value = 137

        with patch.object(sandbox, "is_running", return_value=False):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=None)

        assert diagnostics["sandbox_terminated"] == "true"
        assert "poll=137" in diagnostics["failure_reason"]
        sandbox._sandbox.exec.assert_not_called()

    @pytest.mark.parametrize(
        "probe_stdout, expected, unexpected",
        [
            (
                "api.anthropic.com http_code=200 curl_exit=0\nmcp.eu.posthog.com http_code=000 curl_exit=7",
                "egress blocked",
                "timed out",
            ),
            (
                "api.anthropic.com http_code=200\nmcp.eu.posthog.com http_code=000\nFAILED",
                "egress blocked",
                "timed out",
            ),
            (
                "api.anthropic.com http_code=000 curl_exit=28\nmcp.eu.posthog.com http_code=000 curl_exit=28",
                "timed out",
                "egress blocked",
            ),
            (
                "api.anthropic.com http_code=000 curl_exit=28\nmcp.eu.posthog.com http_code=000 curl_exit=7",
                "egress blocked",
                "timed out",
            ),
            (
                "api.anthropic.com http_code=200 curl_exit=0\nmcp.eu.posthog.com  curl_exit=127",
                "did not run",
                "no egress block detected",
            ),
        ],
        ids=[
            "refused",
            "legacy_image_without_curl_exit",
            "every_host_timed_out",
            "one_refused_one_timed_out",
            "curl_never_ran",
        ],
    )
    @override_settings(MCP_SERVER_URL="https://mcp.eu.posthog.com/mcp", SANDBOX_MCP_URL=None)
    def test_reports_blocked_egress_host(self, probe_stdout: str, expected: str, unexpected: str):
        sandbox = self._sandbox()

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "http_code=" in command:
                return ExecutionResult(stdout=probe_stdout, stderr="", exit_code=0, error=None)
            if "agent-server.log" in command:
                return ExecutionResult(stdout="agent log tail", stderr="", exit_code=0, error=None)
            return ExecutionResult(stdout='{"status":"ok","hasSession":false}', stderr="", exit_code=0, error=None)

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "execute", side_effect=_exec),
        ):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=["github.com"])

        assert diagnostics["sandbox_terminated"] == "false"
        assert expected in diagnostics["failure_reason"]
        assert unexpected not in diagnostics["failure_reason"]
        assert "mcp.eu.posthog.com" in diagnostics["failure_reason"]

    def test_transfer_error_after_a_response_is_not_an_egress_failure(self):
        assert _egress_failure_reason("api.anthropic.com http_code=200 curl_exit=56") is None

    def test_reports_alive_without_session_when_no_block(self):
        sandbox = self._sandbox()

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "http_code=" in command:
                return ExecutionResult(
                    stdout="ai-gateway.us.posthog.com http_code=200", stderr="", exit_code=0, error=None
                )
            return ExecutionResult(stdout="ok", stderr="", exit_code=0, error=None)

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "execute", side_effect=_exec),
        ):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=None)

        assert diagnostics["sandbox_terminated"] == "false"
        assert "never reported hasSession=true" in diagnostics["failure_reason"]
        assert diagnostics["host_pressure"] == "ok"

    def test_reports_running_session_hooks_without_probing_egress(self) -> None:
        sandbox = self._sandbox()

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "/health" in command:
                return ExecutionResult(
                    stdout='{"status":"ok","hasSession":false,"initializationPhase":"setup_hooks"}',
                    stderr="",
                    exit_code=0,
                    error=None,
                )
            return ExecutionResult(stdout="ok", stderr="", exit_code=0, error=None)

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "execute", side_effect=_exec) as execute,
        ):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=["github.com"])

        assert "SessionStart hooks" in diagnostics["failure_reason"]
        assert "egress_probe" not in diagnostics
        assert all("http_code=" not in call.args[0] for call in execute.call_args_list)

    def test_skips_probes_when_the_log_shows_a_missing_credential(self) -> None:
        sandbox = self._sandbox()

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "agent-server.log" in command:
                return ExecutionResult(
                    stdout="[AgentServer] [warn] claude_credential_unavailable", stderr="", exit_code=0, error=None
                )
            return ExecutionResult(stdout="ok", stderr="", exit_code=0, error=None)

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "execute", side_effect=_exec) as execute,
        ):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=["github.com"])

        assert "missing subscription token" in diagnostics["failure_reason"]
        assert "host_pressure" not in diagnostics
        assert all("agent-server.log" in call.args[0] for call in execute.call_args_list)

    def test_host_pressure_probe_failure_keeps_the_failure_reason(self):
        sandbox = self._sandbox()

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "http_code=" in command:
                return ExecutionResult(
                    stdout="ai-gateway.us.posthog.com http_code=200", stderr="", exit_code=0, error=None
                )
            if "cpu_loop_ms" in command:
                raise SandboxTimeoutError(
                    "Execution timed out after 45 seconds",
                    {"sandbox_id": "sb-diag"},
                    cause=TimeoutError("exec returned -1"),
                    capture=False,
                )
            return ExecutionResult(stdout="ok", stderr="", exit_code=0, error=None)

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "execute", side_effect=_exec),
        ):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=None)

        assert "never reported hasSession=true" in diagnostics["failure_reason"]
        assert diagnostics["host_pressure"].startswith("unavailable:")

    def test_host_pressure_probe_script_reports_every_measurement(self):
        completed = subprocess.run(
            ["bash", "-c", HOST_PRESSURE_PROBE_SCRIPT], capture_output=True, text=True, timeout=60, check=False
        )

        assert completed.returncode == 0
        for key in ("loadavg=", "nproc=", "cpu_loop_ms=", "python_spawn_ms=", "cold_read_ms="):
            assert key in completed.stdout

    @pytest.mark.parametrize(
        ("log_bytes", "expected_truncated"),
        [(120, None), (STARTUP_LOG_MAX_BYTES, "true")],
    )
    def test_bounds_the_agent_server_log(self, log_bytes: int, expected_truncated: str | None):
        sandbox = self._sandbox()
        log_commands: list[str] = []

        def _exec(command: str, timeout_seconds: Any = None) -> ExecutionResult:
            if "agent-server.log" in command:
                log_commands.append(command)
                return ExecutionResult(stdout="x" * log_bytes, stderr="", exit_code=0, error=None)
            if "http_code=" in command:
                return ExecutionResult(
                    stdout="ai-gateway.us.posthog.com http_code=200", stderr="", exit_code=0, error=None
                )
            return ExecutionResult(stdout="ok", stderr="", exit_code=0, error=None)

        with (
            patch.object(sandbox, "is_running", return_value=True),
            patch.object(sandbox, "execute", side_effect=_exec),
        ):
            diagnostics = sandbox._diagnose_startup_failure(allowed_domains=None)

        assert log_commands == [
            f"tail -c {STARTUP_LOG_MAX_BYTES} /tmp/agent-server.log 2>/dev/null || echo 'No log file'"
        ]
        assert len(diagnostics["log"]) == log_bytes
        assert diagnostics.get("log_truncated") == expected_truncated


class TestModalSandboxCreateAllowlist:
    def _create_with_config(self, config: SandboxConfig) -> Any:
        mock_sb = MagicMock()
        mock_sb.object_id = "sb-created"
        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox._get_template_image", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", return_value=mock_sb
            ) as mock_create,
        ):
            ModalSandbox.create(config)
        return mock_create

    @staticmethod
    def _assert_outbound_policy(policy: object, *, domains: list[str] | None = None) -> None:
        assert isinstance(policy, OutboundPolicy)
        policy._validate()
        expected_routes = [OutboundRoute.tls(domains=domains)] if domains else []
        expected_routes.append(OutboundRoute.any().block())
        assert policy._to_proto() == OutboundPolicy(routes=expected_routes)._to_proto()

    def test_create_builds_outbound_policy_with_expanded_wildcard_apex_domains(self):
        domains = ["github.com", "api.github.com", "example.com", "*.posthog.com", "api.anthropic.com"]
        config = SandboxConfig(name="t", outbound_domain_allowlist=domains)

        mock_create = self._create_with_config(config)

        kwargs = mock_create.call_args.kwargs
        assert "outbound_domain_allowlist" not in kwargs
        assert "outbound_cidr_allowlist" not in kwargs
        self._assert_outbound_policy(
            kwargs["outbound_policy"],
            domains=[
                "github.com",
                "api.github.com",
                "example.com",
                "*.posthog.com",
                "posthog.com",
                "api.anthropic.com",
            ],
        )

    @pytest.mark.parametrize(
        ("domains", "expected"),
        [
            (["example.com", "*.example.com"], ["example.com", "*.example.com"]),
            (["*.example.com", "example.com"], ["*.example.com", "example.com"]),
            (["*.Example.com", "example.com"], ["*.Example.com", "Example.com"]),
        ],
    )
    def test_expand_wildcard_apex_domains_deduplicates_apex_entries(
        self, domains: list[str], expected: list[str]
    ) -> None:
        assert _expand_wildcard_apex_domains(domains) == expected

    def test_create_omits_outbound_policy_when_allowlist_unset(self):
        config = SandboxConfig(name="t")

        mock_create = self._create_with_config(config)

        kwargs = mock_create.call_args.kwargs
        assert "outbound_policy" not in kwargs
        assert "outbound_domain_allowlist" not in kwargs
        assert "outbound_cidr_allowlist" not in kwargs

    def test_create_blocks_all_outbound_when_allowlist_is_empty(self):
        config = SandboxConfig(name="t", outbound_domain_allowlist=[])

        mock_create = self._create_with_config(config)

        kwargs = mock_create.call_args.kwargs
        assert "outbound_domain_allowlist" not in kwargs
        self._assert_outbound_policy(kwargs["outbound_policy"], domains=None)

    @pytest.mark.parametrize(
        "probe,observation,enrollment",
        [(False, False, False), (True, False, False), (False, True, False), (False, True, True)],
    )
    def test_create_sets_vm_runtime_experimental_option(self, probe: bool, observation: bool, enrollment: bool) -> None:
        if enrollment:
            with override_settings(
                DEBUG=False,
                TEST=False,
                CLOUD_DEPLOYMENT="DEV",
                SANDBOX_PROVIDER="modal",
                AGENT_EGRESS_ENROLLMENT_CONFIG="",
            ):
                config = SandboxConfig(name="enrollment", vm_runtime=True, agent_egress_observation=True)
                mock_create = self._create_with_config(config)
            assert mock_create.call_args.kwargs["experimental_options"] == {
                "vm_runtime": True,
                "vm_sidecar_memory_reserve_mib": 1024,
            }
            assert "outbound_cidr_allowlist" not in mock_create.call_args.kwargs
            assert "outbound_policy" not in mock_create.call_args.kwargs
            return
        config = SandboxConfig(
            name="t",
            vm_runtime=True,
            template=SandboxTemplate.SLIM_BASE,
            agent_egress_probe=probe,
            agent_egress_observation=observation,
        )

        mock_create = self._create_with_config(config)

        expected = (
            {"vm_runtime": True, "vm_sidecar_memory_reserve_mib": 1024}
            if probe or observation
            else {"vm_runtime": True}
        )
        assert mock_create.call_args.kwargs["experimental_options"] == expected
        assert "outbound_cidr_allowlist" not in mock_create.call_args.kwargs
        if probe:
            assert mock_create.call_args.kwargs["name"] == "t"
            self._assert_outbound_policy(mock_create.call_args.kwargs["outbound_policy"], domains=None)
            assert "secrets" not in mock_create.call_args.kwargs
        else:
            assert mock_create.call_args.kwargs["name"].startswith("t-")
            assert "outbound_policy" not in mock_create.call_args.kwargs

    @pytest.mark.parametrize(
        "override",
        [
            {"vm_runtime": False},
            {"agent_egress_probe": True},
            {"outbound_domain_allowlist": []},
            {"block_network": True},
            {"memory_gb": 1},
            {"snapshot_external_id": "im-example"},
            {"resume_snapshot_external_id": "im-example"},
            {"require_snapshot": True},
        ],
    )
    def test_observation_rejects_incompatible_profiles(self, override: dict[str, object]) -> None:
        values = {
            "name": "observation",
            "template": SandboxTemplate.SLIM_BASE,
            "vm_runtime": True,
            "agent_egress_observation": True,
            **override,
        }
        with pytest.raises(ValueError):
            SandboxConfig.model_validate(values)

    @pytest.mark.parametrize(
        "override,allowed",
        [
            ({}, True),
            ({"agent_egress_resume": False}, False),
            ({"agent_egress_observation": False}, False),
            ({"resume_snapshot_external_id": None}, False),
            ({"snapshot_mount_path": None}, False),
            ({"snapshot_mount_path": "/"}, False),
            ({"snapshot_mount_path": "/tmp"}, False),
            ({"snapshot_mount_path": f"{DEFAULT_SANDBOX_WORKING_DIR}/.."}, False),
            ({"snapshot_mount_path": f"{DEFAULT_SANDBOX_WORKING_DIR}/"}, False),
            ({"snapshot_id": "snapshot-example"}, False),
            ({"snapshot_external_id": "im-example"}, False),
            ({"require_snapshot": True}, False),
            ({"vm_runtime": False}, False),
            ({"outbound_domain_allowlist": []}, False),
            ({"block_network": True}, False),
        ],
    )
    def test_egress_resume_requires_an_explicit_directory_handoff(
        self, override: dict[str, object], allowed: bool
    ) -> None:
        values = {
            "name": "enrollment-resume",
            "vm_runtime": True,
            "agent_egress_observation": True,
            "agent_egress_resume": True,
            "resume_snapshot_external_id": "im-example",
            "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
            **override,
        }
        if allowed:
            config = SandboxConfig.model_validate(values)
            assert config.resume_snapshot_external_id == "im-example"
            assert config.snapshot_mount_path == DEFAULT_SANDBOX_WORKING_DIR
        else:
            with pytest.raises(ValueError):
                SandboxConfig.model_validate(values)

    @pytest.mark.parametrize(
        "override",
        [
            {"vm_runtime": False},
            {"template": SandboxTemplate.DEFAULT_BASE},
            {"environment_variables": {"GH_TOKEN": "synthetic"}},
            {"snapshot_external_id": "im-example"},
            {"resume_snapshot_external_id": "im-example"},
            {"base_image_reference": "example.com/image:latest"},
            {"custom_image_name": "custom"},
            {"outbound_domain_allowlist": []},
            {"block_network": True},
            {"memory_gb": 1},
            {"burstable_resources": True},
        ],
    )
    def test_probe_rejects_incompatible_configuration(self, override: dict[str, Any]) -> None:
        values = {
            "name": "probe",
            "template": SandboxTemplate.SLIM_BASE,
            "vm_runtime": True,
            "agent_egress_probe": True,
        }
        with pytest.raises(ValueError, match="fresh, credential-free development or staging VM"):
            SandboxConfig(**(values | override))

    @override_settings(DEBUG=False, TEST=False)
    @pytest.mark.parametrize("observation", [False, True])
    def test_egress_profiles_reject_production_launch(self, observation: bool) -> None:
        with pytest.raises(
            ValueError,
            match="explicit directory handoff" if observation else "fresh, credential-free development or staging VM",
        ):
            SandboxConfig(
                name="probe",
                template=SandboxTemplate.SLIM_BASE,
                vm_runtime=True,
                agent_egress_probe=not observation,
                agent_egress_observation=observation,
            )

    def test_create_attaches_an_exec_readiness_probe_and_waits_on_it(self):
        # Modal raises on wait_until_ready when no probe was attached, so the two must stay paired.
        mock_create = self._create_with_config(SandboxConfig(name="t"))

        assert mock_create.call_args.kwargs["readiness_probe"] == Probe.with_exec(
            "true", interval_ms=READINESS_PROBE_INTERVAL_MS
        )
        mock_create.return_value.wait_until_ready.assert_called_once_with(timeout=READINESS_PROBE_TIMEOUT_SECONDS)


@pytest.mark.django_db
class TestModalSandboxCreateImageFallback:
    """A failed create with an overlaid image must downgrade one step at a time (bare
    snapshot / bare custom image) instead of jumping to the clean base image — jumping
    straight to base silently forfeits the prebaked stack the run was routed onto."""

    def _create_failing_on(self, config: SandboxConfig, *, failing_image: Any, loaded_image: Any) -> tuple[Any, list]:
        mock_sb = MagicMock()
        mock_sb.object_id = "sb-created"
        images_tried: list[Any] = []

        def sandbox_create(**kwargs: Any) -> Any:
            images_tried.append(kwargs["image"])
            if kwargs["image"] is failing_image:
                raise RuntimeError("image build failed")
            return mock_sb

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=loaded_image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id",
                return_value=loaded_image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                return_value=failing_image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", side_effect=sandbox_create
            ),
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception"),
        ):
            sandbox = ModalSandbox.create(config)
        return sandbox, images_tried

    def test_custom_image_overlay_failure_falls_back_to_bare_custom_image(self):
        # The verified failure mode: the local package overlay on the published dev-stack
        # image failed to build and the run silently landed on the clean VM base.
        config = SandboxConfig(name="t", template=SandboxTemplate.VM_BASE, custom_image_name="posthog-dev-stack")
        bare_custom = MagicMock(name="bare_custom")
        overlaid_custom = MagicMock(name="overlaid_custom")

        sandbox, images_tried = self._create_failing_on(config, failing_image=overlaid_custom, loaded_image=bare_custom)

        assert images_tried == [overlaid_custom, bare_custom]
        assert sandbox.config.image_fallback is not None
        assert "custom image posthog-dev-stack" in sandbox.config.image_fallback

    @pytest.mark.parametrize("image_id", ["im-verified", ""])
    def test_protected_dev_stack_never_reads_the_mutable_name(self, image_id: str) -> None:
        DevStackImageTarget.objects.create(
            region=get_instance_region() or "DEV",
            name="posthog-dev-stack",
            active_image_id=image_id,
        )
        config = SandboxConfig(name="t", template=SandboxTemplate.VM_BASE, custom_image_name="posthog-dev-stack")
        custom = MagicMock(name="active")
        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox._get_template_image") as base,
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, *args, **kwargs: image,
            ),
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name") as from_name,
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id", return_value=custom
            ) as from_id,
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create") as create,
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception"),
        ):
            sandbox = ModalSandbox.create(config)
        from_name.assert_not_called()
        if image_id:
            from_id.assert_called_once_with(image_id)
            assert create.call_args.kwargs["image"] is custom
            assert sandbox.config.is_dev_stack_image
        else:
            assert create.call_args.kwargs["image"] is base.return_value
            assert not sandbox.config.is_dev_stack_image
            assert sandbox.config.image_fallback

    def test_falling_back_to_the_base_image_drops_the_dev_stack_cpu_floor(self) -> None:
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            cpu_cores=8,
            memory_gb=16,
            burstable_resources=True,
        )
        bare_custom = MagicMock(name="bare_custom")
        cpu_requests: list[Any] = []
        original_create = MagicMock()

        def sandbox_create(**kwargs: Any) -> Any:
            cpu_requests.append(kwargs["cpu"])
            if kwargs["image"] is bare_custom:
                raise RuntimeError("image build failed")
            return original_create(**kwargs)

        original_create.return_value.object_id = "sb-created"
        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=bare_custom,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                return_value=bare_custom,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", side_effect=sandbox_create
            ),
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception"),
        ):
            sandbox = ModalSandbox.create(config)

        assert cpu_requests == [(2.0, 8.0), (0.5, 8.0)]
        assert sandbox.config.image_fallback is not None
        assert sandbox.config.effective_cpu_request_cores == 0.5

    def test_snapshot_overlay_failure_falls_back_to_bare_snapshot(self):
        config = SandboxConfig(name="t", snapshot_external_id="im-snap-1")
        bare_snapshot = MagicMock(name="bare_snapshot")
        overlaid_snapshot = MagicMock(name="overlaid_snapshot")

        with patch.object(ModalSandbox, "execute", return_value=ExecutionResult(stdout="", stderr="", exit_code=1)):
            sandbox, images_tried = self._create_failing_on(
                config, failing_image=overlaid_snapshot, loaded_image=bare_snapshot
            )

        assert images_tried == [overlaid_snapshot, bare_snapshot]
        # The run still restored from the snapshot — the downgrade only cost the overlay.
        assert sandbox.config.snapshot_restored is True
        assert sandbox.config.image_fallback is not None

    @pytest.mark.parametrize("failure", ["lookup", "create", "readiness"])
    def test_required_snapshot_failure_never_falls_back_to_base(self, failure: str) -> None:
        config = SandboxConfig(name="verification", snapshot_external_id="im-candidate", require_snapshot=True)
        snapshot = MagicMock(name="candidate")
        sandbox = MagicMock(object_id="sb-candidate")
        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox._get_template_image"),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, *args, **kwargs: image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id",
                return_value=snapshot,
                side_effect=RuntimeError("lookup unavailable") if failure == "lookup" else None,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create",
                return_value=sandbox,
                side_effect=RuntimeError("create unavailable") if failure == "create" else None,
            ) as create,
            patch.object(ModalSandbox, "_wait_until_ready", return_value=False),
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception"),
        ):
            with pytest.raises(SandboxProvisionError):
                ModalSandbox.create(config)
        assert create.call_count == (0 if failure == "lookup" else 1)
        if create.called:
            assert create.call_args.kwargs["image"] is snapshot
        if failure == "readiness":
            sandbox.terminate.assert_called_once()

    def test_unrelated_invalid_error_preserves_vm_network_policy_on_fallback(self):
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            outbound_domain_allowlist=["example.com", "*.posthog.com"],
            network_policy_fingerprint="policy-hash",
        )
        bare_custom = MagicMock(name="bare_custom")
        overlaid_custom = MagicMock(name="overlaid_custom")
        mock_sb = MagicMock(object_id="sb-created")
        attempts: list[dict[str, Any]] = []

        def sandbox_create(**kwargs: Any) -> Any:
            attempts.append(kwargs)
            if kwargs["image"] is overlaid_custom:
                raise ModalInvalidError("invalid image reference")
            return mock_sb

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=bare_custom,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                return_value=overlaid_custom,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create",
                side_effect=sandbox_create,
            ),
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception"),
        ):
            ModalSandbox.create(config)

        assert len(attempts) == 2
        assert all(attempt["experimental_options"] == {"vm_runtime": True} for attempt in attempts)
        expected_policy = OutboundPolicy(
            routes=[
                OutboundRoute.tls(domains=["example.com", "*.posthog.com", "posthog.com"]),
                OutboundRoute.any().block(),
            ]
        )._to_proto()
        assert all("outbound_domain_allowlist" not in attempt for attempt in attempts)
        assert all(
            isinstance(attempt["outbound_policy"], OutboundPolicy)
            and attempt["outbound_policy"]._to_proto() == expected_policy
            for attempt in attempts
        )

    @pytest.mark.parametrize(
        ("config_kwargs", "server_error"),
        [
            (
                {
                    "template": SandboxTemplate.VM_BASE,
                    "custom_image_name": "posthog-dev-stack",
                    "outbound_domain_allowlist": ["bad_domain"],
                },
                None,
            ),
            (
                {
                    "template": SandboxTemplate.SLIM_BASE,
                    "vm_runtime": True,
                    "agent_egress_probe": True,
                },
                ModalInvalidError("outbound_policy rejected by Modal"),
            ),
        ],
    )
    def test_network_policy_rejection_is_fatal_without_image_fallback(
        self, config_kwargs: dict[str, Any], server_error: ModalInvalidError | None
    ):
        config = SandboxConfig(
            name="t",
            network_policy_fingerprint="policy-hash",
            **config_kwargs,
        )
        bare_custom = MagicMock(name="bare_custom")
        overlaid_custom = MagicMock(name="overlaid_custom")
        attempts: list[dict[str, Any]] = []

        def sandbox_create(**kwargs: Any) -> Any:
            attempts.append(kwargs)
            kwargs["outbound_policy"]._validate()
            assert server_error is not None
            raise server_error

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=bare_custom,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                return_value=overlaid_custom,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create",
                side_effect=sandbox_create,
            ),
            patch("products.tasks.backend.exceptions.capture_exception"),
        ):
            with pytest.raises(SandboxNetworkPolicyError) as error:
                ModalSandbox.create(config)

        assert error.value.non_retryable is True
        assert len(attempts) == 1
        assert "outbound_domain_allowlist" not in attempts[0]
        assert isinstance(attempts[0]["outbound_policy"], OutboundPolicy)
        assert attempts[0]["experimental_options"]["vm_runtime"] is True

    def _create_with_readiness(
        self,
        config: SandboxConfig,
        *,
        ready: list[bool],
        snapshot_image: Any,
        custom_image: Any,
        executes: list[bool] | None = None,
    ) -> tuple[Any, list]:
        images_tried: list[Any] = []
        outcomes = iter(ready)
        exec_outcomes = iter(executes or [])

        def sandbox_create(**kwargs: Any) -> Any:
            images_tried.append(kwargs["image"])
            sb = MagicMock()
            sb.object_id = f"sb-{len(images_tried)}"
            if not next(outcomes, True):
                sb.wait_until_ready.side_effect = ModalTimeoutError("readiness probe timed out")
            sb.exec.return_value.poll.return_value = 0 if next(exec_outcomes, True) else 137
            return sb

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=custom_image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id",
                return_value=snapshot_image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, template, **kwargs: image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", side_effect=sandbox_create
            ),
        ):
            sandbox = ModalSandbox.create(config)
        return sandbox, images_tried

    def test_wedged_snapshot_restore_recovers_through_custom_image_and_records_fallback(self):
        # A snapshot restore that comes up unresponsive must not jump to the plain base:
        # an internal run routed onto the prebaked dev-stack image should still land on
        # it, and the downgrade must show up on image_fallback, not happen silently.
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            snapshot_external_id="im-snap-1",
        )
        snapshot_image = MagicMock(name="snapshot_image")
        custom_image = MagicMock(name="custom_image")

        sandbox, images_tried = self._create_with_readiness(
            config,
            # Snapshot restore wedged; the recovered dev-stack boot becomes ready.
            ready=[False, True],
            snapshot_image=snapshot_image,
            custom_image=custom_image,
        )

        assert images_tried == [snapshot_image, custom_image]
        assert sandbox.config.snapshot_restored is False
        assert sandbox.config.image_fallback is not None
        assert "snapshot image im-snap-1 (never became ready)" in sandbox.config.image_fallback
        assert "custom image posthog-dev-stack" in sandbox.config.image_fallback

    def test_wedged_dev_stack_boot_is_probed_and_falls_back_to_base(self):
        # The published dev-stack image is itself a filesystem snapshot, so its boot can
        # wedge exactly like a resume restore. Without the probe on this tier, every
        # internal run booting it would be handed a dead sandbox with no detection.
        config = SandboxConfig(name="t", template=SandboxTemplate.VM_BASE, custom_image_name="posthog-dev-stack")
        custom_image = MagicMock(name="custom_image")

        sandbox, images_tried = self._create_with_readiness(
            config,
            ready=[False],
            snapshot_image=MagicMock(name="unused_snapshot"),
            custom_image=custom_image,
        )

        assert len(images_tried) == 2  # dev-stack image, then base
        assert images_tried[0] is custom_image
        assert sandbox.config.image_fallback is not None
        assert "custom image posthog-dev-stack (never became ready)" in sandbox.config.image_fallback
        assert "base image" in sandbox.config.image_fallback

    def test_unready_spec_built_custom_image_falls_back_to_base(self):
        config = SandboxConfig(
            name="t", template=SandboxTemplate.VM_BASE, custom_image_name="posthog-sandbox-custom-2-abc:latest"
        )
        custom_image = MagicMock(name="custom_image")

        sandbox, images_tried = self._create_with_readiness(
            config,
            ready=[False],
            snapshot_image=MagicMock(name="unused_snapshot"),
            custom_image=custom_image,
        )

        assert len(images_tried) == 2
        assert images_tried[0] is custom_image
        assert sandbox.config.image_fallback is not None
        assert "custom image posthog-sandbox-custom-2-abc:latest (never became ready)" in sandbox.config.image_fallback
        assert "base image" in sandbox.config.image_fallback

    def test_every_readiness_downgrade_stays_on_the_fallback_chain(self):
        # The run log reads image_fallback once, so a second downgrade that overwrote the
        # first would hide which snapshot or overlay the run lost.
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            snapshot_external_id="im-snap-1",
        )

        sandbox, images_tried = self._create_with_readiness(
            config,
            ready=[False, False, True],
            snapshot_image=MagicMock(name="snapshot_image"),
            custom_image=MagicMock(name="custom_image"),
        )

        assert len(images_tried) == 3
        assert sandbox.config.image_fallback is not None
        assert "snapshot image im-snap-1 (never became ready) -> custom image posthog-dev-stack" in (
            sandbox.config.image_fallback
        )
        assert "custom image posthog-dev-stack (never became ready) -> base image" in sandbox.config.image_fallback

    def test_every_create_attempt_gets_a_fresh_sandbox_name(self):
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            snapshot_external_id="im-snap-1",
        )
        names: list[str] = []
        ready = iter([False, False, True])

        def sandbox_create(**kwargs: Any) -> Any:
            names.append(kwargs["name"])
            sb = MagicMock()
            sb.object_id = f"sb-{len(names)}"
            if not next(ready):
                sb.wait_until_ready.side_effect = ModalTimeoutError("readiness probe timed out")
            return sb

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=MagicMock(name="custom"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id",
                return_value=MagicMock(name="snapshot"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, template, **kwargs: image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", side_effect=sandbox_create
            ),
        ):
            ModalSandbox.create(config)

        assert len(names) == 3
        assert len(set(names)) == 3
        assert all(name.startswith("t-") for name in names)

    def test_unready_base_image_is_terminated_and_provisioning_fails(self):
        mock_sb = MagicMock()
        mock_sb.object_id = "sb-dead"
        mock_sb.wait_until_ready.side_effect = ModalTimeoutError("readiness probe timed out")

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox._get_template_image", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", return_value=mock_sb),
            patch("products.tasks.backend.exceptions.capture_exception"),
        ):
            with pytest.raises(SandboxProvisionError) as error:
                ModalSandbox.create(SandboxConfig(name="t"))

        mock_sb.terminate.assert_called_once()
        assert error.value.non_retryable is False

    @pytest.mark.parametrize(
        "failure,termination_recovers",
        [
            ("readiness", False),
            ("filesystem", False),
            ("filesystem", True),
            ("rate_limit", False),
            ("rate_limit", True),
        ],
    )
    def test_unready_sandbox_retries_termination_before_failing_provision(
        self, failure: str, termination_recovers: bool
    ) -> None:
        # process-task only records a sandbox id once create() has returned, so an unready
        # sandbox we could not terminate is invisible to every later cleanup path. Failing
        # beats recovering onto the next image and leaving the old one billing.
        mock_sb = MagicMock()
        mock_sb.object_id = "sb-stuck"
        if failure == "readiness":
            mock_sb.wait_until_ready.side_effect = ModalTimeoutError("readiness probe timed out")
        mock_sb.terminate.side_effect = (
            [ModalServiceError("terminate failed"), None]
            if termination_recovers
            else ModalServiceError("terminate failed")
        )
        initialization_error = (
            SandboxRateLimitedError("rate limited", {"sandbox_id": "sb-stuck"})
            if failure == "rate_limit"
            else RuntimeError("filesystem setup failed")
        )

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox._get_template_image", return_value=MagicMock()),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name",
                return_value=MagicMock(name="custom_image"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, template, **kwargs: image,
            ),
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", return_value=mock_sb),
            patch("products.tasks.backend.logic.services.modal_sandbox.time.sleep"),
            patch.object(ModalSandbox, "_prepare_task_filesystem", side_effect=initialization_error),
            patch("products.tasks.backend.exceptions.capture_exception"),
        ):
            with pytest.raises(SandboxRateLimitedError if failure == "rate_limit" else SandboxProvisionError) as error:
                ModalSandbox.create(
                    SandboxConfig(name="t", template=SandboxTemplate.VM_BASE, custom_image_name="posthog-dev-stack")
                )

        assert mock_sb.terminate.call_count == (2 if termination_recovers else UNREADY_TERMINATE_MAX_ATTEMPTS)
        assert error.value.context["sandbox_id"] == "sb-stuck"
        if failure == "rate_limit":
            assert error.value is initialization_error
            assert error.value.next_retry_delay is not None
        elif failure == "filesystem":
            assert error.value.__cause__ is initialization_error
        else:
            assert "Failed to terminate an unready sandbox" in str(error.value)

    def test_create_failure_inside_the_recovery_stays_on_the_fallback_chain(self):
        # The recovery re-enters the image chain, which records its own downgrade on
        # image_fallback. Overwriting that hides the tier the recovery tried and failed on,
        # leaving the run log naming a hop that never happened.
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            snapshot_external_id="im-snap-1",
        )
        snapshot_image = MagicMock(name="snapshot_image")
        custom_image = MagicMock(name="custom_image")
        base_image = MagicMock(name="base_image")
        images_tried: list[Any] = []

        def sandbox_create(**kwargs: Any) -> Any:
            images_tried.append(kwargs["image"])
            if len(images_tried) == 2:
                raise ModalServiceError("custom image unavailable")
            sb = MagicMock()
            sb.object_id = f"sb-{len(images_tried)}"
            if len(images_tried) == 1:
                sb.wait_until_ready.side_effect = ModalTimeoutError("readiness probe timed out")
            return sb

        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()),
            patch("products.tasks.backend.logic.services.modal_sandbox._get_template_image", return_value=base_image),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_name", return_value=custom_image
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id", return_value=snapshot_image
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, template, **kwargs: image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", side_effect=sandbox_create
            ),
            patch("products.tasks.backend.exceptions.capture_exception"),
        ):
            sandbox = ModalSandbox.create(config)

        assert images_tried == [snapshot_image, custom_image, base_image]
        assert sandbox.config.image_fallback == (
            "snapshot image im-snap-1 (never became ready) -> custom image posthog-dev-stack -> base image"
        )

    def test_wedged_directory_mount_recovers_on_same_image_and_names_the_mount(self):
        # A directory resume that wedges the sandbox never changed the boot image — the
        # fallback must say the mount (and the resume state) was dropped, not claim a
        # "snapshot image" downgrade that never happened.
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            resume_snapshot_external_id="im-snap-1",
            snapshot_mount_path=DEFAULT_SANDBOX_WORKING_DIR,
        )
        custom_image = MagicMock(name="custom_image")

        sandbox, images_tried = self._create_with_readiness(
            config,
            # Mounted sandbox wedged; the recreated (mount-free) one becomes ready.
            ready=[False, True],
            snapshot_image=MagicMock(name="snapshot_image"),
            custom_image=custom_image,
        )

        assert images_tried == [custom_image, custom_image]  # same image, mount dropped
        assert sandbox.config.snapshot_restored is False
        assert sandbox.config.image_fallback is not None
        assert "directory resume snapshot im-snap-1" in sandbox.config.image_fallback
        assert "resume state dropped" in sandbox.config.image_fallback
        assert not sandbox.config.image_fallback.startswith("snapshot image")

    def _create_shed_by_the_proxy(self, config: SandboxConfig, *, app_lookup: Any, sandbox_create: Any) -> Any:
        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.modal.enable_output"),
            patch.object(ModalSandbox, "_get_app_for_config", app_lookup),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
                return_value=MagicMock(name="base"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Image.from_id",
                return_value=MagicMock(name="snapshot_image"),
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox._attach_local_package_mounts",
                side_effect=lambda image, template, **kwargs: image,
            ),
            patch(
                "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.create", side_effect=sandbox_create
            ),
            patch("products.tasks.backend.logic.services.modal_sandbox.capture_exception"),
        ):
            with pytest.raises(SandboxRateLimitedError) as error:
                ModalSandbox.create(config)
        return error.value

    @pytest.mark.parametrize("shed_call,expected_operation", [("app_lookup", "lookup"), ("sandbox_create", "create")])
    def test_proxy_rate_limit_never_downgrades_past_the_snapshot_candidate(
        self, shed_call: str, expected_operation: str
    ):
        config = SandboxConfig(name="t", snapshot_external_id="im-snap-1")
        images_tried: list[Any] = []
        app_lookup = MagicMock(return_value=MagicMock())
        if shed_call == "app_lookup":
            app_lookup.side_effect = _modal_wrapped_rate_limit()

        def sandbox_create(**kwargs: Any) -> Any:
            images_tried.append(kwargs["image"])
            raise _modal_wrapped_rate_limit()

        error = self._create_shed_by_the_proxy(config, app_lookup=app_lookup, sandbox_create=sandbox_create)

        assert error.context["operation"] == expected_operation
        assert error.next_retry_delay is not None
        assert len(images_tried) == (0 if shed_call == "app_lookup" else 1)

    def test_proxy_rate_limit_in_the_readiness_probe_terminates_the_restored_sandbox(self):
        config = SandboxConfig(name="t", snapshot_external_id="im-snap-1")
        restored = MagicMock(object_id="sb-restored")
        restored.wait_until_ready.side_effect = _socks_rate_limit()
        images_tried: list[Any] = []

        def sandbox_create(**kwargs: Any) -> Any:
            images_tried.append(kwargs["image"])
            return restored

        error = self._create_shed_by_the_proxy(
            config, app_lookup=MagicMock(return_value=MagicMock()), sandbox_create=sandbox_create
        )

        assert error.context["operation"] == "readiness_probe"
        assert len(images_tried) == 1
        restored.terminate.assert_called_once()

    def test_directory_mount_that_stops_execution_drops_the_mount(self):
        # Modal stops the readiness probe at its first success, so the probe reports on the
        # boot that came before the mount. Only a fresh exec sees a mount that wedged the
        # sandbox, which is the failure the mount fallback exists for.
        config = SandboxConfig(
            name="t",
            template=SandboxTemplate.VM_BASE,
            custom_image_name="posthog-dev-stack",
            resume_snapshot_external_id="im-snap-1",
            snapshot_mount_path=DEFAULT_SANDBOX_WORKING_DIR,
        )
        custom_image = MagicMock(name="custom_image")

        sandbox, images_tried = self._create_with_readiness(
            config,
            ready=[True, True],
            executes=[False, True],
            snapshot_image=MagicMock(name="snapshot_image"),
            custom_image=custom_image,
        )

        assert images_tried == [custom_image, custom_image]
        assert sandbox.config.snapshot_restored is False
        assert sandbox.config.image_fallback is not None
        assert "resume state dropped" in sandbox.config.image_fallback


class TestLaunchDevStackBootstrap:
    def _sandbox(
        self,
        *,
        vm: bool = True,
        custom_image_name: str | None = "posthog-dev-stack",
        snapshot_restored: bool = False,
        resume_snapshot_external_id: str | None = None,
    ) -> Any:
        mock_modal_sandbox = MagicMock()
        mock_modal_sandbox.object_id = "sb-boot"
        config = SandboxConfig(
            name="t",
            vm_runtime=vm,
            custom_image_name=custom_image_name,
            snapshot_restored=snapshot_restored,
            resume_snapshot_external_id=resume_snapshot_external_id,
        )
        with patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()):
            return ModalSandbox(sandbox=mock_modal_sandbox, config=config)

    @pytest.mark.parametrize(
        "exit_code,expected",
        [
            (0, True),  # helper present, launched detached
            (3, False),  # helper absent (downgraded to VM base, pre-helper image) — expected skip
            (1, False),  # genuine launch failure — logged, never surfaced
        ],
    )
    def test_maps_exec_exit_code_to_launch_outcome(self, exit_code: int, expected: bool):
        sandbox = self._sandbox()
        result = ExecutionResult(stdout="", stderr="", exit_code=exit_code, error=None)

        with (
            patch.object(ModalSandbox, "execute", return_value=result) as mock_execute,
            patch.object(ModalSandbox, "_write_required_file"),
        ):
            assert sandbox.launch_dev_stack_bootstrap() is expected

        # Absolute path, not a PATH probe — PATH could be shadowed inside the image.
        assert "/usr/local/bin/bootstrap-dev-stack" in mock_execute.call_args.args[0]

    def test_never_raises_when_exec_fails(self):
        # A warmup hiccup must never fail provisioning — without the overlap, the
        # agent-side bootstrap flow still works.
        sandbox = self._sandbox()

        with patch.object(ModalSandbox, "execute", side_effect=RuntimeError("exec transport lost")):
            assert sandbox.launch_dev_stack_bootstrap() is False

    def test_skips_non_vm_sandboxes_without_exec(self):
        # gVisor sandboxes can never carry the baked helper; probing them would add an
        # exec roundtrip to every default-base provisioning.
        sandbox = self._sandbox(vm=False)

        with patch.object(ModalSandbox, "execute") as mock_execute:
            assert sandbox.launch_dev_stack_bootstrap() is False

        mock_execute.assert_not_called()

    @pytest.mark.parametrize("custom_image_name", [None, "posthog-sandbox-custom-2-abc123:latest"])
    def test_skips_images_other_than_the_dev_stack_image_without_exec(self, custom_image_name: str | None):
        # The backend must never execute a bootstrap script out of a user-authored custom
        # image: this hook runs after credentials land in the sandbox env, so a planted
        # same-named script would hand the image author another member's secrets.
        sandbox = self._sandbox(custom_image_name=custom_image_name)

        with patch.object(ModalSandbox, "execute") as mock_execute:
            assert sandbox.launch_dev_stack_bootstrap() is False

        mock_execute.assert_not_called()

    def test_skips_filesystem_restored_sandboxes_without_exec(self):
        # A filesystem resume boots a mutable snapshot of a prior run's filesystem — a
        # run that processed untrusted repo content and could have replaced the helper —
        # not the vetted image the configured name refers to. The backend must not
        # execute it.
        sandbox = self._sandbox(snapshot_restored=True)

        with patch.object(ModalSandbox, "execute") as mock_execute:
            assert sandbox.launch_dev_stack_bootstrap() is False

        mock_execute.assert_not_called()

    def test_directory_restored_sandboxes_still_get_the_warmup(self):
        # Directory resumes only mount the workspace dir, so /usr/local/bin's helper is
        # still the vetted image's own binary — the warmup must not be lost on the
        # primary resume path.
        sandbox = self._sandbox(snapshot_restored=True, resume_snapshot_external_id="im-dir")
        result = ExecutionResult(stdout="", stderr="", exit_code=0, error=None)

        with (
            patch.object(ModalSandbox, "_write_required_file"),
            patch.object(ModalSandbox, "execute", return_value=result),
        ):
            assert sandbox.launch_dev_stack_bootstrap() is True

    def test_launch_scrubs_environment_so_a_poisoned_workspace_path_cannot_run_with_credentials(self):
        # The exact directory-restore attack: a mounted /tmp/workspace holds an attacker
        # `start-dockerd`, and PATH is a settable sandbox env var pointed at it. The
        # launcher must strip the environment (no injected credentials) and pin PATH to
        # system dirs via an absolute /usr/bin/env, so the helper can never resolve or
        # run the workspace binary with the run's POSTHOG_PERSONAL_API_KEY / GITHUB_TOKEN.
        sandbox = self._sandbox(snapshot_restored=True, resume_snapshot_external_id="im-dir")
        result = ExecutionResult(stdout="", stderr="", exit_code=0, error=None)

        with (
            patch.object(ModalSandbox, "_write_required_file"),
            patch.object(ModalSandbox, "execute", return_value=result) as mock_execute,
        ):
            assert sandbox.launch_dev_stack_bootstrap() is True

        command = mock_execute.call_args.args[0]
        assert "/usr/bin/env -i " in command  # absolute launcher, empty environment
        assert "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" in command
        assert 'DOCKER_CONFIG="$docker_config"' in command
        assert "/usr/bin/mktemp -d /run/posthog-bootstrap-docker." in command
        assert "/tmp/workspace" not in command
        # env -i means no credential is ever named in (or inherited by) the helper's env.
        assert "TOKEN" not in command and "API_KEY" not in command


class TestResourceCreateKwargs:
    def test_flat_scalars_when_not_burstable(self):
        config = SandboxConfig(name="t", cpu_cores=4, memory_gb=16)

        kwargs = _resource_create_kwargs(config)

        # Not burstable -> fixed-size box: request == limit, emitted as flat scalars.
        assert kwargs == {"cpu": 4.0, "memory": 16384}

    def test_tuple_request_and_limit_when_burstable(self):
        config = SandboxConfig(name="t", cpu_cores=4, memory_gb=16, burstable_resources=True)

        kwargs = _resource_create_kwargs(config)

        # Request the 0.5 CPU / 1024 MiB floor, burst up to the configured size (the limit).
        assert kwargs == {"cpu": (0.5, 4.0), "memory": (1024, 16384)}

    def test_floor_is_clamped_to_limit_when_config_is_below_floor(self):
        # A 1 GB / 1-core box whose configured size is at/under the floor still emits a valid
        # (request, limit) pair — the request is clamped so it never exceeds the limit.
        config = SandboxConfig(name="t", cpu_cores=1, memory_gb=1, burstable_resources=True)

        kwargs = _resource_create_kwargs(config)

        assert kwargs == {"cpu": (0.5, 1.0), "memory": (1024, 1024)}

    def test_explicit_request_floor_is_honored_when_burstable(self):
        config = SandboxConfig(
            name="t",
            cpu_cores=8,
            memory_gb=16,
            burstable_resources=True,
            cpu_request_cores=2,
            memory_request_mb=4096,
        )

        kwargs = _resource_create_kwargs(config)

        # Reserve the explicitly requested floor, burst up to the configured limit.
        assert kwargs == {"cpu": (2.0, 8.0), "memory": (4096, 16384)}

    @pytest.mark.parametrize(
        "config_kwargs, expected_cpu, expected_memory",
        [
            ({"vm_runtime": True, "custom_image_name": "posthog-dev-stack"}, (2.0, 8.0), (65536, 65536)),
            (
                {
                    "vm_runtime": True,
                    "custom_image_name": "posthog-dev-stack",
                    "workload": SandboxWorkload.SELF_DRIVING,
                },
                (0.5, 8.0),
                (16384, 16384),
            ),
            (
                {"vm_runtime": True, "custom_image_name": "posthog-dev-stack", "cpu_request_cores": 6},
                (6.0, 8.0),
                (65536, 65536),
            ),
            (
                {"vm_runtime": True, "custom_image_name": "posthog-dev-stack", "cpu_request_cores": 6, "cpu_cores": 4},
                (4.0, 4.0),
                (65536, 65536),
            ),
            ({"vm_runtime": True, "custom_image_name": "posthog-sandbox-custom-other"}, (0.5, 8.0), (16384, 16384)),
            ({"custom_image_name": "posthog-dev-stack"}, (0.5, 8.0), (1024, 16384)),
            (
                {"template": SandboxTemplate.VM_BASE, "custom_image_name": "posthog-dev-stack"},
                (2.0, 8.0),
                (65536, 65536),
            ),
            (
                {"vm_runtime": True, "custom_image_name": "posthog-dev-stack", "memory_gb": 16},
                (2.0, 8.0),
                (65536, 65536),
            ),
            (
                {"vm_runtime": True, "custom_image_name": "posthog-dev-stack", "memory_gb": 80},
                (2.0, 8.0),
                (81920, 81920),
            ),
            (
                {"vm_runtime": True, "custom_image_name": "posthog-dev-stack", "burstable_resources": False},
                8.0,
                65536,
            ),
        ],
    )
    def test_dev_stack_image_resource_floors(
        self,
        config_kwargs: dict[str, Any],
        expected_cpu: float | tuple[float, float],
        expected_memory: int | tuple[int, int],
    ) -> None:
        config = SandboxConfig(name="t", **{"cpu_cores": 8, "burstable_resources": True, **config_kwargs})

        assert _resource_create_kwargs(config) == {"cpu": expected_cpu, "memory": expected_memory}

    def test_vm_runtime_uses_equal_memory_request_and_limit(self):
        config = SandboxConfig(name="t", cpu_cores=4, memory_gb=16, burstable_resources=True, vm_runtime=True)

        kwargs = _resource_create_kwargs(config)

        assert kwargs == {"cpu": (0.5, 4.0), "memory": (16384, 16384)}

    def test_vm_template_uses_equal_memory_request_and_limit(self):
        config = SandboxConfig(
            name="t",
            cpu_cores=4,
            memory_gb=16,
            burstable_resources=True,
            template=SandboxTemplate.VM_BASE,
        )

        kwargs = _resource_create_kwargs(config)

        assert kwargs == {"cpu": (0.5, 4.0), "memory": (16384, 16384)}

    def test_explicit_request_floor_is_clamped_to_limit(self):
        # A request floor above the configured limit is clamped down to the limit.
        config = SandboxConfig(
            name="t",
            cpu_cores=1,
            memory_gb=2,
            burstable_resources=True,
            cpu_request_cores=4,
            memory_request_mb=8192,
        )

        kwargs = _resource_create_kwargs(config)

        assert kwargs == {"cpu": (1.0, 1.0), "memory": (2048, 2048)}


class TestModalSandboxCreateSnapshot:
    @pytest.fixture
    def mock_sandbox(self) -> Any:
        mock_modal_sandbox = MagicMock()
        mock_modal_sandbox.object_id = "test-sandbox-id"
        mock_modal_sandbox.poll.return_value = None  # None => still running

        config = SandboxConfig(name="test-sandbox")
        with patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()):
            return ModalSandbox(sandbox=mock_modal_sandbox, config=config)

    def test_create_snapshot_success(self, mock_sandbox: Any):
        mock_sandbox._sandbox.snapshot_filesystem.return_value = MagicMock(object_id="im-123")

        with patch("products.tasks.backend.exceptions.capture_exception") as capture_exception:
            assert mock_sandbox.create_snapshot() == "im-123"

        capture_exception.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            ModalTimeoutError("Deadline exceeded"),
            ModalConnectionError("connection reset"),
            ModalServiceError("Timeout expired"),
            builtins.TimeoutError("timed out"),
            builtins.ConnectionError("connection error"),
            asyncio.CancelledError(),
        ],
    )
    def test_transient_modal_errors_are_retryable_and_not_captured(self, mock_sandbox: Any, error: BaseException):
        mock_sandbox._sandbox.snapshot_filesystem.side_effect = error

        with (
            patch("products.tasks.backend.exceptions.capture_exception") as capture_exception,
            pytest.raises(SnapshotTimeoutError) as exc,
        ):
            mock_sandbox.create_snapshot()

        # Transient timeouts must stay retryable (Temporal retries) and must not create error-tracking issues.
        assert exc.value.non_retryable is False
        capture_exception.assert_not_called()

    def test_genuine_failure_raises_snapshot_creation_error_and_is_captured(self, mock_sandbox: Any):
        mock_sandbox._sandbox.snapshot_filesystem.side_effect = RuntimeError("Failed to create image")

        with (
            patch("products.tasks.backend.exceptions.capture_exception") as capture_exception,
            pytest.raises(SnapshotCreationError),
        ):
            mock_sandbox.create_snapshot()

        capture_exception.assert_called_once()

    def test_create_directory_snapshot_sets_timeout_and_expiry(self, mock_sandbox: Any):
        mock_sandbox._sandbox.snapshot_directory.return_value = MagicMock(object_id="im-dir-123")

        assert mock_sandbox.create_directory_snapshot("/tmp/workspace", ttl_seconds=3600) == "im-dir-123"

        mock_sandbox._sandbox.snapshot_directory.assert_called_once_with(
            "/tmp/workspace", timeout=DIRECTORY_SNAPSHOT_TIMEOUT_SECONDS, ttl=3600
        )

    def test_publish_filesystem_image_uses_published_image_snapshot_timeout(self, mock_sandbox: Any):
        # The dev-stack bake snapshots multiple GB of docker state; Modal's 55s default
        # (and the regular snapshot budget) time out under it and fail the whole bake.
        image = MagicMock(object_id="im-123")
        mock_sandbox._sandbox.snapshot_filesystem.return_value = image

        assert mock_sandbox.publish_filesystem_image("posthog-dev-stack") == "im-123"

        mock_sandbox._sandbox.snapshot_filesystem.assert_called_once_with(
            timeout=PUBLISHED_IMAGE_SNAPSHOT_TIMEOUT_SECONDS, ttl=None
        )
        image.publish.assert_called_once_with("posthog-dev-stack")

    @pytest.mark.parametrize(
        "error,raises",
        [(None, False), (ModalNotFoundError("gone"), False), (ModalServiceError("unavailable"), True)],
    )
    def test_delete_snapshot_only_tolerates_a_missing_image(self, error: Exception | None, raises: bool) -> None:
        deleted: list[str] = []

        def image_delete(image_id: str) -> None:
            deleted.append(image_id)
            if error is not None:
                raise error

        with (
            patch("modal.image.ImageManager.delete", side_effect=image_delete),
            pytest.raises(ModalServiceError) if raises else nullcontext(),
        ):
            ModalSandbox.delete_snapshot("im-123")

        assert deleted == ["im-123"]


class TestSessionInitProbeHosts:
    @pytest.mark.parametrize(
        ("mcp_server_url", "mcp_url", "expected_host", "unused_host"),
        [
            ("https://mcp.eu.posthog.com/mcp", None, "mcp.eu.posthog.com", "custom-mcp.example.com"),
            (
                "https://mcp.eu.posthog.com/mcp",
                "https://custom-mcp.example.com/mcp",
                "custom-mcp.example.com",
                "mcp.eu.posthog.com",
            ),
        ],
    )
    def test_includes_only_resolved_mcp_host(
        self, mcp_server_url: str, mcp_url: str | None, expected_host: str, unused_host: str
    ):
        with override_settings(MCP_SERVER_URL=mcp_server_url, SANDBOX_MCP_URL=mcp_url):
            hosts = _session_init_probe_hosts()

        assert expected_host in hosts
        assert unused_host not in hosts

    @override_settings(SANDBOX_AI_GATEWAY_URL="https://ai-gateway.dev.posthog.dev")
    def test_includes_configured_gateway_host(self):
        # The agent calls the ai-gateway during session init; if the probe
        # omits its host, a blocked ai-gateway diagnoses as "no egress block
        # detected" (the exact failure class this probe exists to name).
        hosts = _session_init_probe_hosts()
        assert "ai-gateway.dev.posthog.dev" in hosts

    @pytest.mark.parametrize("gateway_url", ["https://api.anthropic.com", None])
    def test_deduplicates_against_static_hosts_and_skips_unset(self, gateway_url: str | None):
        with override_settings(SANDBOX_AI_GATEWAY_URL=gateway_url):
            hosts = _session_init_probe_hosts()
        assert hosts.count("api.anthropic.com") == 1
        assert None not in hosts


def _socks_rate_limit() -> Exception:
    return SocksProxyError("Proxy server unexpectedly closed: 429 Too Many Requests")


def _requests_rate_limit() -> Exception:
    return RequestsProxyError("Tunnel connection failed: 429 Too Many Requests")


def _modal_wrapped_rate_limit() -> Exception:
    error = ModalConnectionError("failed to connect to the modal control plane")
    error.__cause__ = SocksProxyError("429 Too Many Requests")
    return error


RATE_LIMIT_ERRORS = [_socks_rate_limit, _requests_rate_limit, _modal_wrapped_rate_limit]


def _socks_gateway_error() -> Exception:
    # What python_socks raises for a non-200 CONNECT reply: the bare status line, plus the
    # status as a structured `error_code`.
    return SocksProxyError("502 Bad gateway", error_code=502)


def _requests_gateway_error() -> Exception:
    return RequestsProxyError("Tunnel connection failed: 503 Service Unavailable")


def _requests_embedded_gateway_error() -> Exception:
    # A status the marker phrases do not name, buried in the proxy's own prose.
    return RequestsProxyError("Tunnel connection failed: 500 Internal Server Error")


def _modal_wrapped_gateway_error() -> Exception:
    error = ModalConnectionError("failed to connect to the modal control plane")
    error.__cause__ = SocksProxyError("502 Bad gateway", error_code=502)
    return error


GATEWAY_ERRORS = [
    _socks_gateway_error,
    _requests_gateway_error,
    _requests_embedded_gateway_error,
    _modal_wrapped_gateway_error,
]


def _running_process(exit_code: int = 0) -> Any:
    process = MagicMock(returncode=exit_code)
    process.wait.return_value = exit_code
    process.stdout.read.return_value = ""
    process.stderr.read.return_value = ""
    return process


class TestModalSandboxProxyRateLimit:
    @pytest.fixture
    def mock_sandbox(self) -> Any:
        mock_modal_sandbox = MagicMock()
        mock_modal_sandbox.object_id = "test-sandbox-id"
        mock_modal_sandbox.poll.return_value = None
        mock_modal_sandbox.exec.return_value = _running_process()

        credentials = MagicMock()
        credentials.url = "https://test-sandbox.modal.run"
        credentials.token = "test-connect-token"
        mock_modal_sandbox.create_connect_token.return_value = credentials

        with patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock()):
            return ModalSandbox(sandbox=mock_modal_sandbox, config=SandboxConfig(name="test-sandbox"))

    @pytest.mark.parametrize("make_error", RATE_LIMIT_ERRORS)
    @pytest.mark.parametrize("operation", ["poll", "exec"])
    def test_proxy_rate_limit_raises_retryable_error(self, make_error: Any, operation: str, mock_sandbox: Any):
        if operation == "poll":
            mock_sandbox._sandbox.poll.side_effect = make_error()
        else:
            mock_sandbox._sandbox.exec.side_effect = make_error()

        with pytest.raises(SandboxRateLimitedError) as exc:
            mock_sandbox.get_status() if operation == "poll" else mock_sandbox.execute("echo hi")

        assert exc.value.context["operation"] == operation
        assert exc.value.context["sandbox_id"] == "test-sandbox-id"
        assert exc.value.non_retryable is False
        assert exc.value.next_retry_delay is not None

    @pytest.mark.parametrize("make_error", GATEWAY_ERRORS)
    @pytest.mark.parametrize("operation", ["poll", "exec"])
    def test_control_plane_gateway_error_raises_retryable_error(
        self, make_error: Any, operation: str, mock_sandbox: Any
    ):
        if operation == "poll":
            mock_sandbox._sandbox.poll.side_effect = make_error()
        else:
            mock_sandbox._sandbox.exec.side_effect = make_error()

        with pytest.raises(SandboxControlPlaneUnavailableError) as exc:
            mock_sandbox.get_status() if operation == "poll" else mock_sandbox.execute("echo hi")

        assert exc.value.context["operation"] == operation
        assert exc.value.context["sandbox_id"] == "test-sandbox-id"
        assert exc.value.non_retryable is False

    def test_gateway_error_is_not_captured_to_error_tracking(self, mock_sandbox: Any):
        mock_sandbox._sandbox.exec.side_effect = _socks_gateway_error()

        with patch("products.tasks.backend.exceptions.capture_exception") as capture:
            with pytest.raises(SandboxControlPlaneUnavailableError):
                mock_sandbox.execute("echo hi")

        capture.assert_not_called()

    @pytest.mark.parametrize(
        "message",
        [
            "500 lines of output were truncated",
            # A bare status line, but from an exception that never wraps a CONNECT reply —
            # must not be read as a control-plane status just because it fullmatches one.
            "500 Internal Server Error",
        ],
    )
    def test_provider_error_that_merely_opens_with_a_number_stays_generic(self, message: str, mock_sandbox: Any):
        mock_sandbox._sandbox.exec.side_effect = RuntimeError(message)

        with pytest.raises(SandboxExecutionError) as exc:
            mock_sandbox.execute("echo hi")

        assert not isinstance(exc.value, SandboxControlPlaneError)

    def test_non_gateway_proxy_error_stays_generic(self, mock_sandbox: Any):
        mock_sandbox._sandbox.exec.side_effect = RequestsProxyError("Tunnel connection failed: 407 Proxy Auth Required")

        with pytest.raises(SandboxExecutionError) as exc:
            mock_sandbox.execute("echo hi")

        assert not isinstance(exc.value, SandboxControlPlaneError)

    def test_get_by_id_rate_limit_is_not_reported_as_missing_sandbox(self):
        handle = MagicMock()
        handle.poll.side_effect = _modal_wrapped_rate_limit()
        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.modal.Sandbox.from_id",
            return_value=handle,
        ):
            with pytest.raises(SandboxRateLimitedError) as exc:
                ModalSandbox.get_by_id("sb-123")

        assert not isinstance(exc.value, SandboxNotFoundError)
        assert exc.value.context["operation"] == "lookup"

    def test_list_dir_reports_symlinks_as_themselves_through_a_bounded_listing(self, mock_sandbox: Any):
        stdout = "f\t12\t5.5\tMEMORY.md\0l\t11\t5.5\tlink.md\0d\t0\t5.5\tnested\0p\t0\t5.5\tpipe.md\0"
        execute = MagicMock(return_value=ExecutionResult(stdout=stdout, stderr="", exit_code=0))
        mock_sandbox.execute = execute

        assert mock_sandbox.list_dir("/tmp/workspace/memory", limit=201) == [
            SandboxDirEntry(name="MEMORY.md", kind="file", size=12, mtime=5.5),
            SandboxDirEntry(name="link.md", kind="symlink", size=11, mtime=5.5),
            SandboxDirEntry(name="nested", kind="dir", size=0, mtime=5.5),
            SandboxDirEntry(name="pipe.md", kind="other", size=0, mtime=5.5),
        ]
        assert execute.call_args.args[0].endswith(" | head -z -n 201")
        mock_sandbox._sandbox.filesystem.list_files.assert_not_called()

    def test_list_dir_of_a_missing_directory_is_none(self, mock_sandbox: Any):
        mock_sandbox.execute = MagicMock(return_value=ExecutionResult(stdout="", stderr="", exit_code=3))

        assert mock_sandbox.list_dir("/tmp/workspace/memory") is None

    @pytest.mark.parametrize(
        "file_type, mode, size, read_exit_code, expected",
        [
            (ModalFileType.FILE, stat.S_IFREG | 0o644, 8, 0, b"# Memory"),
            (ModalFileType.SYMLINK, stat.S_IFLNK | 0o777, 8, 0, None),
            (ModalFileType.FILE, stat.S_IFREG | 0o644, 11, 0, None),
            # A FIFO would block head until a writer appears.
            (ModalFileType.FILE, stat.S_IFIFO | 0o644, 0, 0, None),
            # The file vanished or became a directory after the stat, so head failed.
            (ModalFileType.FILE, stat.S_IFREG | 0o644, 8, 1, None),
        ],
    )
    def test_read_file_reads_only_small_regular_files_through_a_capped_read(
        self, mock_sandbox: Any, file_type: Any, mode: int, size: int, read_exit_code: int, expected: bytes | None
    ):
        mock_sandbox._sandbox.filesystem.stat.return_value = ModalFileInfo(
            name="MEMORY.md",
            path="/tmp/workspace/memory/MEMORY.md",
            type=file_type,
            size=size,
            mode=mode,
            permissions="rw-r--r--",
            owner="root",
            group="root",
            modified_time=0.0,
            symlink_target=None,
        )
        stdout = base64.b64encode(b"# Memory").decode() if read_exit_code == 0 else ""
        execute = MagicMock(return_value=ExecutionResult(stdout=stdout, stderr="", exit_code=read_exit_code))
        mock_sandbox.execute = execute

        assert mock_sandbox.read_file("/tmp/workspace/memory/MEMORY.md", 10) == expected
        if not stat.S_ISREG(mode) or size > 10:
            execute.assert_not_called()
        else:
            assert execute.call_args.args[0].startswith("set -o pipefail; head -c 11 -- ")
        mock_sandbox._sandbox.filesystem.read_bytes.assert_not_called()

    def test_write_file_rate_limit_skips_exec_fallback(self, mock_sandbox: Any):
        mock_sandbox._sandbox.filesystem.write_bytes.side_effect = _socks_rate_limit()

        with pytest.raises(SandboxRateLimitedError) as exc:
            mock_sandbox.write_file("/tmp/target", b"payload")

        assert exc.value.context["operation"] == "filesystem_write"
        mock_sandbox._sandbox.exec.assert_not_called()

    def test_write_file_rate_limit_in_fallback_skips_cleanup(self, mock_sandbox: Any):
        mock_sandbox._sandbox.filesystem.write_bytes.side_effect = RuntimeError("filesystem unavailable")
        mock_sandbox._sandbox.exec.side_effect = _socks_rate_limit()

        with pytest.raises(SandboxRateLimitedError):
            mock_sandbox.write_file("/tmp/target", b"payload")

        assert mock_sandbox._sandbox.exec.call_count == 1

    @pytest.mark.parametrize("task_filesystem", [False, True])
    def test_bounded_timeout_uses_the_sandbox_timeout_error(self, mock_sandbox: Any, task_filesystem: bool) -> None:
        process = _running_process()
        process.returncode = -1
        mock_sandbox._sandbox.exec.return_value = process
        with pytest.raises(SandboxTimeoutError):
            if task_filesystem:
                mock_sandbox.execute_in_task_filesystem("sleep 2", timeout_seconds=1, max_output_bytes=16)
            else:
                mock_sandbox.execute_bounded("sleep 2", timeout_seconds=1, max_output_bytes=16)

    @pytest.mark.parametrize("task_filesystem", [False, True])
    def test_bounded_execution_rejects_output_before_reading_more(
        self, mock_sandbox: Any, task_filesystem: bool
    ) -> None:
        from products.tasks.backend.logic.services.sandbox import SandboxOutputTooLarge

        def chunks():
            yield b"123456"
            yield b"789"
            pytest.fail("Read past the output budget")

        process = _running_process()
        process.stdout = chunks()
        mock_sandbox._sandbox.exec.return_value = process
        with pytest.raises(SandboxOutputTooLarge):
            if task_filesystem:
                mock_sandbox.execute_in_task_filesystem("echo sample", timeout_seconds=5, max_output_bytes=8)
            else:
                mock_sandbox.execute_bounded("echo sample", timeout_seconds=5, max_output_bytes=8)
        process.wait.assert_not_called()

    @pytest.mark.parametrize("stage", ["wait", "iterate"])
    def test_execute_stream_rate_limit_propagates(self, stage: str, mock_sandbox: Any):
        process = _running_process()
        if stage == "wait":
            process.wait.side_effect = _socks_rate_limit()
        else:
            process.stdout.__iter__.side_effect = _socks_rate_limit()
        mock_sandbox._sandbox.exec.return_value = process

        stream = mock_sandbox.execute_stream("echo hi")

        with pytest.raises(SandboxRateLimitedError) as exc:
            stream.wait() if stage == "wait" else list(stream.iter_stdout())

        assert exc.value.context["operation"] == "exec"

    def test_get_connect_credentials_rate_limit(self, mock_sandbox: Any):
        mock_sandbox._sandbox.create_connect_token.side_effect = _requests_rate_limit()

        with pytest.raises(SandboxRateLimitedError) as exc:
            mock_sandbox.get_connect_credentials()

        assert exc.value.context["operation"] == "create_connect_token"

    def test_consecutive_commands_reuse_one_liveness_poll(self, mock_sandbox: Any):
        clock = {"now": 1000.0}

        with patch(
            "products.tasks.backend.logic.services.modal_sandbox.time.monotonic",
            side_effect=lambda: clock["now"],
        ):
            mock_sandbox.execute("echo one")
            mock_sandbox.execute("echo two")

            assert mock_sandbox._sandbox.poll.call_count == 1

            clock["now"] += RUNNING_STATUS_CACHE_SECONDS + 1
            mock_sandbox.execute("echo three")

            assert mock_sandbox._sandbox.poll.call_count == 2
