import io
import tarfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

from asgiref.sync import async_to_sync
from modal.exception import NotFoundError as ModalNotFoundError
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from parameterized import parameterized

from posthog.temporal.common.utils import asyncify

from products.tasks.backend.facade.sandbox import SandboxExecutionError, SandboxNotFoundError, SandboxNotRunningError
from products.wizard.backend.logic.artifacts.config import MAX_GIT_DIFF_BYTES
from products.wizard.backend.logic.workers.commands import wizard_handoff_output_path, wizard_result_output_path
from products.wizard.backend.logic.workers.config import (
    LOCAL_WIZARD_ARCHIVE_PATH,
    LOCAL_WIZARD_INSTALL_PATH,
    WIZARD_DIFF_OUTPUT_PATH,
    WIZARD_PACKAGE_INSTALL_PATH,
    local_wizard_source_root,
)
from products.wizard.backend.logic.workers.contracts import RepositoryPullRequest
from products.wizard.backend.logic.workers.errors import (
    InvalidContextMillVersionError,
    InvalidWizardProgramCommandError,
    InvalidWizardVersionError,
)
from products.wizard.backend.logic.workers.repository_publisher import RepositoryPublishingError
from products.wizard.backend.logic.workers.service import (
    GitRepositoryCloneRequest,
    GitRepositoryHandoffRequest,
    WizardExecutionRequest,
    WizardWorkerExecutionError,
    WizardWorkerProvisionRequest,
    WizardWorkerResult,
    WizardWorkerTimeoutError,
    clone_repository,
    create_git_repository_handoff,
    destroy_worker,
    discover_apps,
    execute_wizard,
    measure_worker_usage,
    prepare_local_wizard,
    provision_wizard_worker,
)
from products.wizard.backend.logic.workers.wizard_error_output import WizardErrorLine
from products.wizard.backend.observability.tracing import wizard_span


@pytest.fixture
def span_exporter() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch("products.wizard.backend.observability.tracing.tracer", provider.get_tracer("test.wizard")):
        yield exporter
    provider.shutdown()


def _execution_result(*, stdout: str = "", stderr: str = "", exit_code: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=exit_code)


@override_settings(DEBUG=False, LOCAL_WIZARD_ROOT="/tmp/posthog-wizard")
def test_local_wizard_source_is_disabled_outside_debug_mode() -> None:
    assert local_wizard_source_root() is None


@override_settings(DEBUG=True, SANDBOX_MCP_URL="http://host.docker.internal:8787/mcp")
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
@patch("products.wizard.backend.logic.workers.service.create_wizard_oauth_access_token_for_user")
@patch("products.wizard.backend.logic.workers.service.User.objects.get")
def test_provision_worker_configures_wizard_environment(
    get_user: MagicMock,
    create_wizard_token: MagicMock,
    get_sandbox_class: MagicMock,
    span_exporter: InMemorySpanExporter,
) -> None:
    request = WizardWorkerProvisionRequest(team_id=7, created_by_id=13, run_id=uuid4())
    create_wizard_token.return_value = "wizard-secret"
    get_sandbox_class.return_value.create.return_value.id = "worker-id"

    provisioning = provision_wizard_worker(request)

    get_sandbox_class.return_value.create.return_value.start_cpu_billing_sampler.assert_called_once_with()

    assert provisioning.sandbox_id == "worker-id"
    assert provisioning.resource_usage.cpu_cores == 2
    assert provisioning.resource_usage.memory_gb == 4
    assert provisioning.resource_usage.disk_size_gb == 16
    assert provisioning.resource_usage.ttl_seconds == 75 * 60
    get_user.assert_called_once_with(id=request.created_by_id)
    config = get_sandbox_class.return_value.create.call_args.args[0]
    assert "GITHUB_TOKEN" not in config.environment_variables
    assert config.environment_variables["POSTHOG_WIZARD_API_KEY"] == "wizard-secret"
    assert config.environment_variables["MCP_URL"] == "http://host.docker.internal:8787/mcp"
    assert config.environment_variables["POSTHOG_WIZARD_RUN_ID"] == str(request.run_id)
    assert config.environment_variables["POSTHOG_TASK_RUN_ID"] == str(request.run_id)
    assert "POSTHOG_TASK_ID" not in config.environment_variables
    assert config.environment_variables["POSTHOG_HANDOFF_OUTPUT_PATH"] == wizard_handoff_output_path(request.run_id)
    assert config.environment_variables["POSTHOG_RESULT_OUTPUT_PATH"] == wizard_result_output_path(request.run_id)
    assert config.ttl_seconds == 75 * 60

    spans = {span.name: span for span in span_exporter.get_finished_spans()}
    attributes = spans["wizard.worker.provision"].attributes
    assert attributes is not None
    assert attributes["team_id"] == request.team_id
    assert attributes["wizard.run_id"] == str(request.run_id)
    assert "wizard.sandbox.create" in spans
    assert all("wizard-secret" not in span.to_json() for span in spans.values())


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
@patch("products.wizard.backend.logic.workers.service.create_wizard_oauth_access_token_for_user")
@patch("products.wizard.backend.logic.workers.service.User.objects.get")
def test_provision_worker_returns_sandbox_when_cpu_sampler_fails(
    _get_user: MagicMock,
    _create_wizard_token: MagicMock,
    get_sandbox_class: MagicMock,
) -> None:
    request = WizardWorkerProvisionRequest(team_id=7, created_by_id=13, run_id=uuid4())
    _create_wizard_token.return_value = "wizard-secret"
    sandbox = get_sandbox_class.return_value.create.return_value
    sandbox.id = "worker-id"
    sandbox.start_cpu_billing_sampler.side_effect = SandboxNotRunningError(
        "Sandbox is not running.", {}, RuntimeError("stopped"), capture=False
    )

    provisioning = provision_wizard_worker(request)

    assert provisioning.sandbox_id == "worker-id"


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_usage_measurement_uses_wizard_cpu_request(get_sandbox_class: MagicMock) -> None:
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.config.cpu_cores = 4
    sandbox.read_cpu_usage_usec.return_value = 100
    sandbox.read_billed_cpu_usage_usec.side_effect = lambda: int(sandbox.config.cpu_cores * 1_000_000)

    usage = measure_worker_usage("worker-id")

    assert usage is not None
    assert usage.cpu_usage_usec == 100
    assert usage.billed_cpu_usage_usec == 2_000_000


@pytest.mark.parametrize("cpu_usage", [None, 100])
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_usage_measurement_preserves_cpu_when_billing_read_is_unavailable(
    get_sandbox_class: MagicMock, cpu_usage: int | None
) -> None:
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.read_cpu_usage_usec.return_value = cpu_usage
    sandbox.read_billed_cpu_usage_usec.side_effect = ModalNotFoundError("sandbox unavailable")

    usage = measure_worker_usage("worker-id")

    if cpu_usage is None:
        assert usage is None
    else:
        assert usage is not None
        assert usage.cpu_usage_usec == cpu_usage
        assert usage.billed_cpu_usage_usec is None


@override_settings(DEBUG=False, SANDBOX_MCP_URL="http://host.docker.internal:8787/mcp")
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
@patch("products.wizard.backend.logic.workers.service.create_wizard_oauth_access_token_for_user")
@patch("products.wizard.backend.logic.workers.service.User.objects.get")
def test_provision_worker_ignores_local_mcp_endpoint_outside_debug_mode(
    get_user: MagicMock,
    create_wizard_token: MagicMock,
    get_sandbox_class: MagicMock,
) -> None:
    request = WizardWorkerProvisionRequest(team_id=7, created_by_id=13, run_id=uuid4())
    create_wizard_token.return_value = "wizard-secret"
    get_sandbox_class.return_value.create.return_value.id = "worker-id"

    provision_wizard_worker(request)

    config = get_sandbox_class.return_value.create.call_args.args[0]
    assert "MCP_URL" not in config.environment_variables


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
@patch("products.wizard.backend.logic.workers.service.get_github_token")
def test_clone_repository_uses_integration_token(
    get_github_token: MagicMock,
    get_sandbox_class: MagicMock,
    span_exporter: InMemorySpanExporter,
) -> None:
    request = GitRepositoryCloneRequest(
        sandbox_id="worker-id",
        team_id=2,
        github_integration_id=17,
        repository="PostHog/PostHog",
    )
    get_github_token.return_value = "github-secret"
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.clone_repository.return_value = _execution_result()
    sandbox.execute.return_value = _execution_result()

    with wizard_span("request") as parent:
        root_path = async_to_sync(asyncify(clone_repository))(request)

    assert root_path == "/tmp/workspace/repos/posthog/posthog"
    get_github_token.assert_called_once_with(2, 17)
    get_sandbox_class.return_value.get_by_id.assert_called_once_with(request.sandbox_id)
    sandbox.clone_repository.assert_called_once_with(
        request.repository, github_token="github-secret", shallow=True, branch=None
    )
    sanitize_command = sandbox.execute.call_args.args[0]
    assert "github-secret" not in sanitize_command
    assert "https://github.com/PostHog/PostHog.git" in sanitize_command

    spans = {span.name: span for span in span_exporter.get_finished_spans()}
    preparation = spans["wizard.repository.prepare"]
    assert preparation.context is not None
    assert preparation.parent is not None
    assert preparation.parent.span_id == parent.get_span_context().span_id
    for name in ("wizard.repository.credentials", "wizard.repository.clone", "wizard.repository.sanitize_remote"):
        child = spans[name]
        assert child.context is not None
        assert child.parent is not None
        assert child.parent.span_id == preparation.context.span_id
        assert child.context.trace_id == parent.get_span_context().trace_id
        assert child.start_time is not None and child.end_time is not None
        assert child.end_time >= child.start_time
    assert all("github-secret" not in span.to_json() for span in spans.values())


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
@patch("products.wizard.backend.logic.workers.service.get_github_token", return_value="github-secret")
def test_clone_repository_rejects_clone_failure(
    _get_github_token: MagicMock,
    get_sandbox_class: MagicMock,
    span_exporter: InMemorySpanExporter,
) -> None:
    request = GitRepositoryCloneRequest(
        sandbox_id="worker-id",
        team_id=2,
        github_integration_id=17,
        repository="PostHog/PostHog",
    )
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.clone_repository.return_value = _execution_result(
        stderr="fatal: https://x-access-token:github-secret@github.com/PostHog/PostHog.git not found",
        exit_code=128,
    )

    with pytest.raises(WizardWorkerExecutionError) as error:
        clone_repository(request)

    assert "github-secret" not in str(error.value)
    assert "[REDACTED]" in str(error.value)

    spans = {span.name: span for span in span_exporter.get_finished_spans()}
    for name in ("wizard.repository.clone", "wizard.repository.prepare"):
        span = spans[name]
        assert span.status.status_code == StatusCode.ERROR
        assert span.status.description is None
        assert span.attributes is not None
        assert span.attributes["error.type"] == "WizardWorkerExecutionError"
        assert not span.events
    attributes = spans["wizard.repository.clone"].attributes
    assert attributes is not None
    assert attributes["process.exit.code"] == 128
    assert "wizard.repository.sanitize_remote" not in spans
    assert all(
        "github-secret" not in span.to_json() and "PostHog/PostHog" not in span.to_json() for span in spans.values()
    )


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_prepare_local_wizard_uploads_source_and_builds_it(get_sandbox_class: MagicMock, tmp_path: Path) -> None:
    source_root = tmp_path / "wizard"
    source_root.mkdir()
    (source_root / "package.json").write_text('{"name":"@posthog/wizard"}')
    (source_root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'")
    (source_root / "pnpm-workspace.yaml").write_text("packages: []")
    (source_root / "bin.ts").write_text("export {}")
    (source_root / "src").mkdir()
    (source_root / "src" / "error.ts").write_text("export const code = 'sdk_missing'")
    (source_root / ".env").write_text("SECRET=value")
    (source_root / "node_modules").mkdir()
    (source_root / "node_modules" / "dependency.js").write_text("ignored")
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.write_file.return_value = _execution_result()
    sandbox.execute.return_value = _execution_result()

    prepare_local_wizard("worker-id", source_root)

    archive = sandbox.write_file.call_args.args[1]
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as value:
        names = set(value.getnames())

    assert "src/error.ts" in names
    assert ".env" not in names
    assert "node_modules/dependency.js" not in names
    sandbox.write_file.assert_called_once_with(LOCAL_WIZARD_ARCHIVE_PATH, archive)
    command = sandbox.execute.call_args.args[0]
    assert LOCAL_WIZARD_INSTALL_PATH in command
    assert "WIZARD_BUILD_NODE_ENV=ci pnpm exec tsdown" in command
    assert "pnpm build" not in command


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_prepare_local_wizard_reports_build_stderr(get_sandbox_class: MagicMock, tmp_path: Path) -> None:
    source_root = tmp_path / "wizard"
    source_root.mkdir()
    (source_root / "package.json").write_text('{"name":"@posthog/wizard"}')
    (source_root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'")
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.write_file.return_value = _execution_result()
    sandbox.execute.return_value = _execution_result(
        stdout="Build complete",
        stderr="Local build failed",
        exit_code=1,
    )

    with pytest.raises(WizardWorkerExecutionError) as error:
        prepare_local_wizard("worker-id", source_root)

    assert error.value.detail == "Build complete\nLocal build failed"


@parameterized.expand(
    (
        (
            "default",
            (),
            f"node {WIZARD_PACKAGE_INSTALL_PATH}/node_modules/@posthog/wizard/dist/bin.js --headless-DONOTUSE-EXPERIMENTAL",
        ),
        (
            "nested",
            ("audit", "web-analytics"),
            f"node {WIZARD_PACKAGE_INSTALL_PATH}/node_modules/@posthog/wizard/dist/bin.js audit web-analytics --headless-DONOTUSE-EXPERIMENTAL",
        ),
    )
)
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_execute_wizard_uses_selected_program(
    _name: str,
    program_command: tuple[str, ...],
    expected_invocation: str,
    get_sandbox_class: MagicMock,
) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version="2.60.0",
        program_command=program_command,
        use_local_wizard_source=False,
    )
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.execute.return_value = _execution_result()

    execute_wizard(request)

    get_sandbox_class.return_value.get_by_id.assert_called_once_with(request.sandbox_id)
    command = sandbox.execute.call_args.args[0]
    assert expected_invocation in command
    assert f"--prefix {WIZARD_PACKAGE_INSTALL_PATH}" in command
    assert "--registry=https://registry.npmjs.org" in command
    assert command.index("npm ") < command.index(f"cd {request.workspace_path}")
    assert "wizard-secret" not in command


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        pytest.param(
            [_execution_result(), _execution_result(stdout='{"selection": null}')],
            {"selection": None},
            id="reads the result file",
        ),
        pytest.param(
            [_execution_result(exit_code=1, stderr='phw-error: {"code": "PHW_DETECT_INCOMPLETE"}')],
            "PHW_DETECT_INCOMPLETE",
            id="fails with the wizard's own error",
        ),
        pytest.param([_execution_result(), _execution_result(stdout='{"selection": ')], None, id="cut result"),
        pytest.param([_execution_result(), _execution_result(exit_code=1)], None, id="no result file"),
        pytest.param([_execution_result(exit_code=124)], WizardWorkerTimeoutError, id="timed out"),
    ],
)
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_discover_apps_returns_the_result_or_fails(
    get_sandbox_class: MagicMock, results: list[SimpleNamespace], expected: object
) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version="3.1.0",
        program_command=(),
    )
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.execute.side_effect = results

    if isinstance(expected, dict):
        assert discover_apps(request) == expected
        assert "--discovery-only" in sandbox.execute.call_args_list[0].args[0]
    elif expected is WizardWorkerTimeoutError:
        with pytest.raises(WizardWorkerTimeoutError):
            discover_apps(request)
    else:
        with pytest.raises(WizardWorkerExecutionError) as error:
            discover_apps(request)
        assert (error.value.wizard_error.code if error.value.wizard_error else None) == expected


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_execute_wizard_uses_prepared_local_wizard(get_sandbox_class: MagicMock) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version="2.60.0",
        program_command=("audit", "web-analytics"),
        use_local_wizard_source=True,
    )
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.execute.return_value = _execution_result()

    execute_wizard(request)

    command = sandbox.execute.call_args.args[0]
    assert f"node {LOCAL_WIZARD_INSTALL_PATH}/dist/bin.js audit web-analytics" in command
    assert "npm " not in command


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_execute_wizard_rejects_program_options(get_sandbox_class: MagicMock) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version="2.60.0",
        program_command=("--base-url",),
    )

    with pytest.raises(InvalidWizardProgramCommandError, match="Invalid Wizard program command"):
        execute_wizard(request)

    get_sandbox_class.return_value.get_by_id.return_value.execute.assert_not_called()


@parameterized.expand(
    [
        ("wizard", "^2.60.0", None, InvalidWizardVersionError, "Invalid Wizard version"),
        ("context_mill", "2.60.0", "latest", InvalidContextMillVersionError, "Invalid context-mill version"),
    ]
)
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_execute_wizard_rejects_mutable_version(
    _name: str,
    wizard_version: str,
    context_mill_version: str | None,
    expected_error: type[ValueError],
    expected_message: str,
    get_sandbox_class: MagicMock,
) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version=wizard_version,
        program_command=(),
        context_mill_version=context_mill_version,
    )

    with pytest.raises(expected_error, match=expected_message):
        execute_wizard(request)

    get_sandbox_class.return_value.get_by_id.return_value.execute.assert_not_called()


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_execute_wizard_maps_command_timeout(get_sandbox_class: MagicMock) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version="2.60.0",
        program_command=(),
    )
    get_sandbox_class.return_value.get_by_id.return_value.execute.return_value = _execution_result(exit_code=124)

    with pytest.raises(WizardWorkerTimeoutError):
        execute_wizard(request)


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_execute_wizard_surfaces_wizard_error_code(get_sandbox_class: MagicMock) -> None:
    request = WizardExecutionRequest(
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        team_id=7,
        wizard_version="2.60.0",
        program_command=("audit",),
    )
    get_sandbox_class.return_value.get_by_id.return_value.execute.return_value = _execution_result(
        stderr='Audit failed\nphw-error: {"code":"PHW_DETECT_NO_POSTHOG_SDK","message":"Missing SDK"}',
        exit_code=1,
    )

    with pytest.raises(WizardWorkerExecutionError) as error:
        execute_wizard(request)

    assert error.value.wizard_error == WizardErrorLine(code="PHW_DETECT_NO_POSTHOG_SDK", message="Missing SDK")


@pytest.mark.parametrize(
    "result_read,result_file",
    (
        pytest.param(_execution_result(stdout='{"version": 1}'), b'{"version": 1}', id="result_file_read"),
        # Bytes the sandbox client cannot decode make the read raise; the file is optional, so the
        # handoff carries on without it.
        pytest.param(
            SandboxExecutionError("Undecodable output", {"sandbox_id": "worker-id"}, cause=RuntimeError("utf-8")),
            None,
            id="result_file_unreadable",
        ),
    ),
)
@patch("products.wizard.backend.logic.workers.service.stage_publishable_changes")
@patch("products.wizard.backend.logic.workers.service.create_pull_request")
@patch("products.wizard.backend.logic.workers.service.create_signed_commit")
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_git_repository_handoff_captures_diff_and_publishes_pull_request(
    get_sandbox_class: MagicMock,
    create_signed_commit: MagicMock,
    create_pull_request: MagicMock,
    stage_publishable_changes: MagicMock,
    result_read: object,
    result_file: bytes | None,
) -> None:
    request = GitRepositoryHandoffRequest(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=17,
        repository="PostHog/PostHog",
        base_branch="release/next",
    )
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.execute.side_effect = (
        _execution_result(stdout="diff --git a/a b/a\n"),
        result_read,
        _execution_result(stdout="# Setup report\n\nAll done.\n"),
    )
    branch = f"posthog/wizard-{request.run_id.hex[:12]}"
    pull_request = RepositoryPullRequest(
        repository=request.repository,
        number=123,
        url="https://github.com/posthog/posthog/pull/123",
        head_branch=branch,
        base_branch="master",
    )
    create_pull_request.return_value = pull_request

    result = create_git_repository_handoff(request)

    assert result == WizardWorkerResult(
        diff=b"diff --git a/a b/a\n", pull_request=pull_request, result_file=result_file
    )
    assert "git diff --cached" in sandbox.execute.call_args_list[0].args[0]
    assert WIZARD_DIFF_OUTPUT_PATH in sandbox.execute.call_args_list[0].args[0]
    assert f"head -c {MAX_GIT_DIFF_BYTES + 1}" in sandbox.execute.call_args_list[0].args[0]
    assert wizard_result_output_path(request.run_id) in sandbox.execute.call_args_list[1].args[0]
    assert wizard_handoff_output_path(request.run_id) in sandbox.execute.call_args_list[2].args[0]
    assert "head -c 60000" in sandbox.execute.call_args_list[2].args[0]
    stage_publishable_changes.assert_called_once_with(sandbox, request.workspace_path)
    create_signed_commit.assert_called_once_with(
        sandbox,
        team_id=request.team_id,
        integration_id=request.github_integration_id,
        repository=request.repository,
        branch=branch,
        message="Set up PostHog",
        source="wizard",
    )
    create_pull_request.assert_called_once_with(
        team_id=request.team_id,
        integration_id=request.github_integration_id,
        repository=request.repository,
        head_branch=branch,
        base_branch="release/next",
        title="Instrument application with PostHog",
        body="# Setup report\n\nAll done.",
        source="wizard",
    )


@pytest.mark.parametrize(
    "handoff_result",
    (
        _execution_result(exit_code=1),
        _execution_result(stdout="  \n"),
    ),
)
@patch("products.wizard.backend.logic.workers.service.stage_publishable_changes")
@patch("products.wizard.backend.logic.workers.service.create_pull_request")
@patch("products.wizard.backend.logic.workers.service.create_signed_commit")
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
@patch("products.wizard.backend.logic.workers.service.wizard_observability.handoff_body_fallback")
def test_git_repository_handoff_uses_generic_body_when_handoff_is_unavailable(
    handoff_body_fallback: MagicMock,
    get_sandbox_class: MagicMock,
    create_signed_commit: MagicMock,
    create_pull_request: MagicMock,
    _stage_publishable_changes: MagicMock,
    handoff_result: SimpleNamespace,
) -> None:
    request = GitRepositoryHandoffRequest(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=17,
        repository="PostHog/PostHog",
    )
    sandbox = get_sandbox_class.return_value.get_by_id.return_value
    sandbox.execute.side_effect = (
        _execution_result(stdout="diff --git a/a b/a\n"),
        _execution_result(exit_code=1),
        handoff_result,
    )

    create_git_repository_handoff(request)

    assert create_pull_request.call_args.kwargs["body"] == (
        "This pull request contains changes created by Wizard, PostHog's setup agent."
    )
    handoff_body_fallback.assert_called_once_with(request.team_id, request.run_id)


@pytest.mark.parametrize("retryable", [True, False])
@patch("products.wizard.backend.logic.workers.service.stage_publishable_changes")
@patch("products.wizard.backend.logic.workers.service.create_signed_commit")
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_git_repository_handoff_keeps_publishing_failures_retryable_only_when_transient(
    get_sandbox_class: MagicMock,
    create_signed_commit: MagicMock,
    _stage_publishable_changes: MagicMock,
    retryable: bool,
) -> None:
    request = GitRepositoryHandoffRequest(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=17,
        repository="PostHog/PostHog",
    )
    get_sandbox_class.return_value.get_by_id.return_value.execute.return_value = _execution_result(
        stdout="diff --git a/a b/a\n"
    )
    create_signed_commit.side_effect = RepositoryPublishingError("GitHub failed.", retryable=retryable)

    with pytest.raises(WizardWorkerExecutionError) as error:
        create_git_repository_handoff(request)

    assert error.value.stage == "publishing"
    assert error.value.retryable is retryable


@patch("products.wizard.backend.logic.workers.service.stage_publishable_changes")
@patch("products.wizard.backend.logic.workers.service.create_pull_request")
@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_git_repository_handoff_skips_publish_without_changes(
    get_sandbox_class: MagicMock,
    create_pull_request: MagicMock,
    _stage_publishable_changes: MagicMock,
) -> None:
    request = GitRepositoryHandoffRequest(
        team_id=7,
        run_id=uuid4(),
        sandbox_id="worker-id",
        workspace_path="/tmp/workspace/repos/posthog/posthog",
        github_integration_id=17,
        repository="PostHog/PostHog",
    )
    get_sandbox_class.return_value.get_by_id.return_value.execute.side_effect = (
        _execution_result(),
        _execution_result(stdout='{"version": 1}'),
    )

    result = create_git_repository_handoff(request)

    # A run that changed no code still hands back the program's result file.
    assert result == WizardWorkerResult(diff=b"", pull_request=None, result_file=b'{"version": 1}')
    create_pull_request.assert_not_called()


@patch("products.wizard.backend.logic.workers.service.get_sandbox_class")
def test_destroy_worker_accepts_already_destroyed_sandbox(get_sandbox_class: MagicMock) -> None:
    get_sandbox_class.return_value.get_by_id.side_effect = SandboxNotFoundError(
        "Worker not found.",
        {"sandbox_id": "worker-id"},
        RuntimeError("not found"),
    )

    destroy_worker("worker-id")
