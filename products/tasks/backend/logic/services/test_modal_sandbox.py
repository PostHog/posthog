import re
import shutil
import subprocess
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import override_settings

from modal.exception import TimeoutError as ModalTimeoutError

from products.tasks.backend.constants import DEFAULT_SANDBOX_WORKING_DIR
from products.tasks.backend.exceptions import SandboxExecutionError
from products.tasks.backend.logic.services.modal_sandbox import (
    DEFAULT_MODAL_APP_NAME,
    LOCAL_MODAL_AGENT_SHADOW_DIR,
    LOCAL_MODAL_DOCKERFILES,
    LOCAL_MODAL_HOGLI_SHIM_SCRIPT,
    LOCAL_MODAL_NOTEBOOK_KERNEL_DIR,
    LOCAL_MODAL_NOTEBOOK_KERNEL_MODULE,
    NOTEBOOK_MODAL_APP_NAME,
    SELF_DRIVING_MODAL_APP_NAME,
    STREAMLIT_MODAL_APP_NAME,
    ModalSandbox,
    _prepare_local_modal_build_context,
    _published_image_for_checkout,
)
from products.tasks.backend.logic.services.sandbox import (
    FULL_HISTORY_ORIGIN_PRODUCTS,
    SELF_DRIVING_ORIGIN_PRODUCTS,
    ExecutionResult,
    SandboxConfig,
    SandboxStatus,
    SandboxTemplate,
    SandboxWorkload,
    get_sandbox_class_for_backend,
    needs_full_history,
    workload_for_origin_product,
)
from products.tasks.backend.models import Task


def test_destroy_updates_status_before_modal_termination_settles(mocker):
    handle = MagicMock(object_id="sb-test")
    handle.poll.return_value = None
    mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
    sandbox = ModalSandbox(handle, SandboxConfig(name="test"))

    sandbox.destroy()

    assert sandbox.get_status() == SandboxStatus.SHUTDOWN
    handle.terminate.assert_called_once_with()


class TestModalSandboxWriteFile:
    def test_required_file_write_failure_raises(self, mocker):
        handle = MagicMock(object_id="sb-test")
        handle.poll.return_value = None
        mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
        sandbox = ModalSandbox(handle, SandboxConfig(name="test"))
        mocker.patch.object(
            sandbox,
            "write_file",
            return_value=ExecutionResult(stdout="", stderr="", exit_code=1, error="atomic_move"),
        )

        with pytest.raises(SandboxExecutionError, match="Failed to write required sandbox file") as error:
            sandbox._write_required_file("/etc/agentsh/config.yaml", b"config")

        assert error.value.context["sandbox_id"] == "sb-test"
        assert error.value.context["path"] == "/etc/agentsh/config.yaml"
        assert error.value.context["exit_code"] == "1"
        assert error.value.context["write_stage"] == "atomic_move"

    def test_exec_fallback_moves_into_place_within_the_last_write_command(self, mocker):
        handle = MagicMock(object_id="sb-test")
        handle.poll.return_value = None
        handle.filesystem.write_bytes.side_effect = RuntimeError("fs tool failed")
        mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
        sandbox = ModalSandbox(handle, SandboxConfig(name="test"))
        execute = mocker.patch.object(
            sandbox,
            "execute",
            return_value=ExecutionResult(stdout="", stderr="", exit_code=0),
        )

        result = sandbox.write_file("/tmp/credentials", b"token=value\x00")

        assert result.exit_code == 0
        assert execute.call_count == 1
        command = execute.call_args_list[0].args[0]
        assert "base64 -d >" in command
        assert "dG9rZW49dmFsdWUA" in command
        assert "umask 077 &&" in command
        assert "rm -f /tmp/credentials.tmp-*" in command
        assert " && mv /tmp/credentials.tmp-" in command

    @pytest.mark.parametrize("task_filesystem", [False, True])
    def test_uses_bounded_exec_path_when_timeout_is_set(self, mocker, task_filesystem: bool) -> None:
        handle = MagicMock(object_id="sb-test")
        handle.poll.return_value = None
        mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
        sandbox = ModalSandbox(handle, SandboxConfig(name="test"))
        execute = mocker.patch.object(
            sandbox,
            "execute",
            return_value=ExecutionResult(stdout="", stderr="", exit_code=0),
        )

        if task_filesystem:
            sandbox.execute_in_task_filesystem("echo ready", timeout_seconds=30)
        else:
            sandbox.write_file("/tmp/credentials", b"token=value\x00", timeout_seconds=30)

        handle.filesystem.write_bytes.assert_not_called()
        assert all(call.kwargs["timeout_seconds"] == 30 for call in execute.call_args_list)

    def test_chunks_large_exec_fallback_payloads(self, mocker):
        handle = MagicMock(object_id="sb-test")
        handle.poll.return_value = None
        handle.filesystem.write_bytes.side_effect = RuntimeError("fs tool failed")
        mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
        sandbox = ModalSandbox(handle, SandboxConfig(name="test"))
        execute = mocker.patch.object(
            sandbox,
            "execute",
            return_value=ExecutionResult(stdout="", stderr="", exit_code=0),
        )

        sandbox.write_file("/tmp/output", b"x" * 100_000)

        write_commands = [call.args[0] for call in execute.call_args_list]
        assert len(write_commands) == 3
        assert " && mv /tmp/output.tmp-" in write_commands[-1]
        assert all(" && mv " not in command for command in write_commands[:-1])
        assert all(len(command) < 51_000 for command in write_commands)
        assert [len(command.splitlines()[1]) for command in write_commands] == [50_000, 50_000, 33_336]

    def test_returns_exec_fallback_failure(self, mocker):
        handle = MagicMock(object_id="sb-test")
        handle.poll.return_value = None
        handle.filesystem.write_bytes.side_effect = RuntimeError("fs tool failed")
        mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
        sandbox = ModalSandbox(handle, SandboxConfig(name="test"))
        mocker.patch.object(
            sandbox,
            "execute",
            return_value=ExecutionResult(stdout="", stderr="write failed", exit_code=1),
        )

        result = sandbox.write_file("/tmp/credentials", b"token=value\x00")

        assert result.exit_code == 1
        assert result.error == "exec_write"

    def test_returns_atomic_move_failure(self, mocker):
        handle = MagicMock(object_id="sb-test")
        handle.poll.return_value = None
        mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
        sandbox = ModalSandbox(handle, SandboxConfig(name="test"))
        mocker.patch.object(
            sandbox,
            "execute",
            side_effect=[
                ExecutionResult(stdout="", stderr="move failed", exit_code=1),
                ExecutionResult(stdout="", stderr="", exit_code=0),
            ],
        )

        result = sandbox.write_file("/tmp/credentials", b"token=value\x00")

        assert result.exit_code == 1
        assert result.error == "atomic_move"


@pytest.fixture
def patched_modal(mocker):
    fake_sandbox = MagicMock()
    fake_sandbox.object_id = "sb-test"
    fake_sandbox.poll.return_value = None
    fake_sandbox.exec.return_value.stdout.read.return_value = ""
    fake_sandbox.exec.return_value.stderr.read.return_value = ""
    fake_sandbox.exec.return_value.returncode = 0

    mocker.patch.object(ModalSandbox, "_get_app_for_config", return_value=MagicMock())
    mocker.patch(
        "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
        return_value=MagicMock(),
    )
    create = mocker.patch("modal.Sandbox.create", return_value=fake_sandbox)
    return create


class TestModalSandboxVmRuntime:
    @pytest.mark.parametrize(
        "template, vm_runtime, expected_experimental_options",
        [
            (SandboxTemplate.DEFAULT_BASE, True, {"vm_runtime": True}),
            (SandboxTemplate.DEFAULT_BASE, False, None),
            # VM_BASE forces vm_runtime even when the flag is explicitly False.
            (SandboxTemplate.VM_BASE, False, {"vm_runtime": True}),
        ],
    )
    def test_vm_runtime_experimental_option(self, patched_modal, template, vm_runtime, expected_experimental_options):
        ModalSandbox.create(SandboxConfig(name="test", template=template, vm_runtime=vm_runtime))

        kwargs = patched_modal.call_args.kwargs
        if expected_experimental_options is None:
            assert "experimental_options" not in kwargs
        else:
            assert kwargs["experimental_options"] == expected_experimental_options


class TestModalSandboxDirectorySnapshotMount:
    @pytest.mark.parametrize(
        "mount_path, expect_mounted",
        [
            (DEFAULT_SANDBOX_WORKING_DIR, True),
            # Legacy captures of the system temp dir: re-mounting replaces the live /tmp and
            # kills Modal's in-sandbox helpers — must never reach mount_image again.
            ("/tmp", False),
            # Upstream validation strips a disallowed path; the missing path must not be
            # re-defaulted into a mount of mismatched content.
            (None, False),
        ],
    )
    def test_directory_snapshot_mount_guard(self, patched_modal, mocker, mount_path, expect_mounted):
        snapshot_image = MagicMock()
        mocker.patch("modal.Image.from_id", return_value=snapshot_image)
        fake_sandbox = patched_modal.return_value
        # The post-mount probe runs a command in the mounted sandbox; let it pass.
        fake_sandbox.exec.return_value.poll.return_value = 0

        sandbox = ModalSandbox.create(
            SandboxConfig(
                name="test",
                template=SandboxTemplate.DEFAULT_BASE,
                resume_snapshot_external_id="im-dir",
                snapshot_mount_path=mount_path,
            )
        )

        if expect_mounted:
            fake_sandbox.mount_image.assert_called_once_with(mount_path, snapshot_image)
            assert sandbox.config.snapshot_restored is True
        else:
            fake_sandbox.mount_image.assert_not_called()
            assert sandbox.config.snapshot_restored is False

    @pytest.mark.parametrize(
        "restore",
        [
            {
                "resume_snapshot_external_id": "im-snap",
                "snapshot_mount_path": DEFAULT_SANDBOX_WORKING_DIR,
            },
            {"snapshot_external_id": "im-snap"},
        ],
    )
    def test_wedged_restore_falls_back_to_base_image(self, patched_modal, mocker, restore):
        snapshot_image = MagicMock()
        mocker.patch("modal.Image.from_id", return_value=snapshot_image)
        wedged = MagicMock()
        wedged.object_id = "sb-wedged"
        wedged.wait_until_ready.side_effect = ModalTimeoutError("readiness probe timed out")
        fresh = MagicMock()
        fresh.object_id = "sb-fresh"
        patched_modal.side_effect = [wedged, fresh]

        sandbox = ModalSandbox.create(
            SandboxConfig(
                name="test",
                template=SandboxTemplate.DEFAULT_BASE,
                **restore,
            )
        )

        if "resume_snapshot_external_id" in restore:
            wedged.mount_image.assert_called_once_with(DEFAULT_SANDBOX_WORKING_DIR, snapshot_image)
        else:
            wedged.mount_image.assert_not_called()
        wedged.terminate.assert_called_once()
        assert sandbox.id == "sb-fresh"
        assert sandbox.config.snapshot_restored is False


class TestModalSandboxAppRouting:
    PRODUCTION_APP_NAMES = frozenset(
        {
            DEFAULT_MODAL_APP_NAME,
            NOTEBOOK_MODAL_APP_NAME,
            STREAMLIT_MODAL_APP_NAME,
            SELF_DRIVING_MODAL_APP_NAME,
        }
    )

    @pytest.fixture
    def app_lookup(self, mocker):
        return mocker.patch("modal.App.lookup", return_value=MagicMock())

    @pytest.mark.parametrize(
        "template, workload, expected_app",
        [
            (SandboxTemplate.DEFAULT_BASE, SandboxWorkload.DEFAULT, DEFAULT_MODAL_APP_NAME),
            (SandboxTemplate.DEFAULT_BASE, SandboxWorkload.SELF_DRIVING, SELF_DRIVING_MODAL_APP_NAME),
            # Self-driving runs on the VM runtime stay in the self-driving app.
            (SandboxTemplate.VM_BASE, SandboxWorkload.SELF_DRIVING, SELF_DRIVING_MODAL_APP_NAME),
            # Product templates own their app regardless of workload.
            (SandboxTemplate.NOTEBOOK_BASE, SandboxWorkload.SELF_DRIVING, NOTEBOOK_MODAL_APP_NAME),
            (SandboxTemplate.STREAMLIT_BASE, SandboxWorkload.SELF_DRIVING, STREAMLIT_MODAL_APP_NAME),
        ],
    )
    def test_app_resolution(self, app_lookup, template, workload, expected_app):
        ModalSandbox._get_app_for_config(SandboxConfig(name="test", template=template, workload=workload))

        app_lookup.assert_called_once_with(expected_app, create_if_missing=True)

    def test_created_sandbox_is_booked_against_the_workload_app(self, mocker, app_lookup):
        mocker.patch(
            "products.tasks.backend.logic.services.modal_sandbox._get_template_image",
            return_value=MagicMock(),
        )
        create = mocker.patch("modal.Sandbox.create", return_value=MagicMock(object_id="sb-test"))

        ModalSandbox.create(SandboxConfig(name="test", workload=SandboxWorkload.SELF_DRIVING))

        app_lookup.assert_any_call(SELF_DRIVING_MODAL_APP_NAME, create_if_missing=True)
        assert create.call_args.kwargs["app"] is app_lookup.return_value

    @pytest.mark.parametrize("backend", ["modal_docker", "modal_evals"])
    @pytest.mark.parametrize(
        "template",
        [
            SandboxTemplate.DEFAULT_BASE,
            SandboxTemplate.VM_BASE,
            SandboxTemplate.NOTEBOOK_BASE,
            SandboxTemplate.STREAMLIT_BASE,
        ],
    )
    @pytest.mark.parametrize("workload", [SandboxWorkload.DEFAULT, SandboxWorkload.SELF_DRIVING])
    def test_local_and_eval_providers_never_resolve_a_production_app(self, app_lookup, backend, template, workload):
        # Every app name has to be a class attribute for the provider subclasses to shadow it.
        # A module constant read directly would leak local and eval boxes into a production app.
        sandbox_cls = get_sandbox_class_for_backend(backend)
        assert issubclass(sandbox_cls, ModalSandbox)

        sandbox_cls._get_app_for_config(SandboxConfig(name="test", template=template, workload=workload))

        assert app_lookup.call_args.args[0] not in self.PRODUCTION_APP_NAMES


class TestSelfDrivingWorkloadMapping:
    @pytest.mark.parametrize(
        "origin_product, expected",
        [
            (Task.OriginProduct.SIGNAL_REPORT, SandboxWorkload.SELF_DRIVING),
            (Task.OriginProduct.SIGNALS_SCOUT, SandboxWorkload.SELF_DRIVING),
            (Task.OriginProduct.REVIEW_HOG, SandboxWorkload.SELF_DRIVING),
            (Task.OriginProduct.USER_CREATED, SandboxWorkload.DEFAULT),
            (Task.OriginProduct.SLACK, SandboxWorkload.DEFAULT),
            (Task.OriginProduct.LOOP, SandboxWorkload.DEFAULT),
            (None, SandboxWorkload.DEFAULT),
        ],
    )
    def test_workload_for_origin_product(self, origin_product, expected):
        value = origin_product.value if origin_product is not None else None

        assert workload_for_origin_product(value) == expected

    def test_every_self_driving_origin_is_a_real_origin_product(self):
        # The set is held as strings to keep the sandbox layer model-free, so a renamed or
        # removed OriginProduct would otherwise silently drop that product out of the fleet.
        assert SELF_DRIVING_ORIGIN_PRODUCTS <= {choice.value for choice in Task.OriginProduct}


class TestFullHistoryOriginProducts:
    @pytest.mark.parametrize(
        "origin_product, expected",
        [
            (Task.OriginProduct.SIGNAL_REPORT, True),
            (Task.OriginProduct.SIGNALS_SCOUT, True),
            (Task.OriginProduct.REVIEW_HOG, False),
            (Task.OriginProduct.ERROR_TRACKING, False),
            (Task.OriginProduct.USER_CREATED, False),
            (None, False),
        ],
    )
    def test_needs_full_history(self, origin_product, expected):
        value = origin_product.value if origin_product is not None else None

        assert needs_full_history(value) is expected

    def test_every_full_history_origin_is_a_real_origin_product(self):
        assert FULL_HISTORY_ORIGIN_PRODUCTS <= {choice.value for choice in Task.OriginProduct}


class TestLocalModalBuildContext:
    def test_base_context_carries_the_sources_its_dockerfile_copies(self):
        # The base Dockerfile's first stage COPYs and builds the agent-shadow observer, and it
        # COPYs the hogli shim onto PATH, so the trimmed DEBUG context must carry both or every
        # local sandbox fails at image build.
        _prepare_local_modal_build_context.cache_clear()
        with (
            patch("products.tasks.backend.logic.services.modal_sandbox.LocalSkillsCache"),
            patch("products.tasks.backend.logic.services.modal_sandbox.populate_skills_directory"),
        ):
            _dockerfile_path, context_dir = _prepare_local_modal_build_context(SandboxTemplate.DEFAULT_BASE)
        try:
            root = Path(context_dir)
            assert (root / LOCAL_MODAL_AGENT_SHADOW_DIR / "go.mod").is_file()
            assert (root / LOCAL_MODAL_AGENT_SHADOW_DIR / "main.go").is_file()
            assert (root / LOCAL_MODAL_HOGLI_SHIM_SCRIPT).is_file()
            assert (root / "products/tasks/backend/sandbox/images/task_filesystem.py").is_file()
            assert (root / "products/tasks/backend/sandbox/images/build_assignee_evidence.py").is_file()
            assert (root / "products/signals/scripts/score_assignees.py").is_file()
            assert (root / "packages/owners-yaml/owners_yaml/resolver.py").is_file()
        finally:
            shutil.rmtree(context_dir, ignore_errors=True)
            _prepare_local_modal_build_context.cache_clear()

    @pytest.mark.parametrize("dockerfile", sorted(LOCAL_MODAL_DOCKERFILES.values()), ids=lambda path: path.name)
    def test_dockerfile_has_no_empty_unquoted_arg_default(self, dockerfile: Path):
        lines = (Path(settings.BASE_DIR) / dockerfile).read_text().splitlines()
        bare = [line for line in lines if re.fullmatch(r"ARG\s+\w+=\s*", line)]
        assert bare == [], (
            f"{dockerfile} declares an ARG with an empty unquoted default. Modal's Dockerfile parser rejects it "
            'in DEBUG builds, although BuildKit accepts it. Write ARG NAME="" instead.'
        )

    def test_notebook_context_carries_the_baked_kernel_package(self):
        # DEBUG builds the notebook image from this trimmed context, not the repo root, so a
        # Dockerfile COPY whose source is missing here fails the build and no notebook
        # sandbox starts. The registry path in production never exercises it.
        _prepare_local_modal_build_context.cache_clear()
        _dockerfile_path, context_dir = _prepare_local_modal_build_context(SandboxTemplate.NOTEBOOK_BASE)
        try:
            root = Path(context_dir)
            assert (root / LOCAL_MODAL_NOTEBOOK_KERNEL_MODULE).is_file()
            assert (root / LOCAL_MODAL_NOTEBOOK_KERNEL_DIR / "server.py").is_file()
            assert not (root / LOCAL_MODAL_NOTEBOOK_KERNEL_DIR / "__pycache__").exists()
        finally:
            shutil.rmtree(context_dir, ignore_errors=True)
            _prepare_local_modal_build_context.cache_clear()


class TestPublishedImageForCheckout:
    IMAGE = "ghcr.io/posthog/posthog-sandbox-base"
    REFERENCE = f"{IMAGE}@sha256:abc"
    DOCKERFILE = (
        "FROM ubuntu:24.04\nARG AGENT_VERSION=2.4.1\nARG AGENT_TARBALL_SHA256=aaa\nRUN install-agent\n"
        "COPY packages/agent/agent-shadow/ ./\nCOPY --from=builder /out /usr/local/bin/\n"
    )
    SHADOW = "packages/agent/agent-shadow/main.go"
    BUILDER_OUTPUT = "out/agent-shadow"
    AGENT_BUMP = DOCKERFILE.replace("2.4.1", "2.4.2").replace("aaa", "bbb")

    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        dockerfile = tmp_path / "products/tasks/backend/sandbox/images/Dockerfile.sandbox-base"
        dockerfile.parent.mkdir(parents=True)
        dockerfile.write_text(self.DOCKERFILE)
        for source in (self.SHADOW, self.BUILDER_OUTPUT):
            (tmp_path / source).parent.mkdir(parents=True)
            (tmp_path / source).write_text("package main\n")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=tmp_path, check=True)
        return tmp_path

    @pytest.mark.parametrize(
        "force, dockerfile, changed_source, registry_fails, expected",
        [
            (False, DOCKERFILE, None, False, REFERENCE),
            (False, AGENT_BUMP, None, False, REFERENCE),
            (False, AGENT_BUMP.replace("install-agent", "install-agent --verbose"), None, False, None),
            (False, DOCKERFILE.replace("ubuntu:24.04", "debian"), None, False, None),
            (False, DOCKERFILE, SHADOW, False, None),
            (False, DOCKERFILE, BUILDER_OUTPUT, False, REFERENCE),
            (False, DOCKERFILE, None, True, None),
            (True, DOCKERFILE, None, False, None),
        ],
        ids=[
            "inputs_match",
            "agent_pin_bump_only",
            "agent_pin_bump_and_other_change",
            "inputs_differ",
            "copied_source_changed",
            "unrelated_file_changed",
            "registry_unreachable",
            "force_local_build",
        ],
    )
    def test_pulls_only_when_inputs_match_master(
        self, repo, force, dockerfile, changed_source, registry_fails, expected
    ):
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        (repo / "products/tasks/backend/sandbox/images/Dockerfile.sandbox-base").write_text(dockerfile)
        if changed_source is not None:
            (repo / changed_source).write_text("package changed\n")
        registry = patch(
            "products.tasks.backend.logic.services.modal_sandbox._published_master_image",
            side_effect=ConnectionError("ghcr.io unreachable") if registry_fails else None,
            return_value=(self.REFERENCE, revision),
        )
        with override_settings(BASE_DIR=str(repo), SANDBOX_FORCE_LOCAL_IMAGE_BUILD=force), registry:
            assert (
                _published_image_for_checkout(self.IMAGE, LOCAL_MODAL_DOCKERFILES[SandboxTemplate.DEFAULT_BASE])
                == expected
            )
