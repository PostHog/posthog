from __future__ import annotations

import os
import sys
import json
import time
import asyncio
import logging
import zipfile
import itertools
import subprocess
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.db import InterfaceError, OperationalError

import requests_mock
from redis.exceptions import (
    ConnectionError as RedisConnectionError,
    TimeoutError as RedisTimeoutError,
)

from products.aeo.backend.facade.contracts import AI_VISIBILITY_ACCESS_FLAG
from products.posthog_ai.eval_harness import long_lived_subprocess
from products.posthog_ai.eval_harness.harness import services
from products.posthog_ai.eval_harness.harness.ports import FLAGS_SERVICE_PORT, FLAGS_SERVICE_REDIS_PORT
from products.posthog_ai.eval_harness.harness.services import (
    ensure_ai_gateway_binary,
    maintain_ai_gateway_mint_key,
    package_local_skills_archive,
    provision_ai_gateway_mint_key,
    run_mcp_flag_overrides,
    start_mcp_server,
)
from products.posthog_ai.eval_harness.harness.skill_snapshot import SkillSnapshot
from products.posthog_ai.eval_harness.long_lived_subprocess import (
    LongLivedSubprocessManager,
    SubprocessReadinessTimeout,
    SubprocessStartupError,
    redact_url_credentials,
)
from products.tasks.backend.exceptions import ProcessTaskFatalError
from products.tasks.backend.logic.services.local_skills import (
    ENV_EVAL_SKILLS_MANIFEST,
    ENV_LOCAL_SKILLS_HOST_PATH,
    populate_skills_directory,
    verify_eval_skills,
)
from products.tasks.backend.logic.services.skill_manifest import hash_skill_files, verify_skill_files


@pytest.mark.parametrize("retain", [False, True])
def test_skill_snapshot_keeps_branch_files_when_the_build_directory_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retain: bool
) -> None:
    monkeypatch.setattr("products.posthog_ai.eval_harness.harness.skill_snapshot.LOGS_ROOT", tmp_path / "logs")
    source = tmp_path / "built"
    skill = source / "sample" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("branch version")
    with ExitStack() as stack:
        snapshot = SkillSnapshot.capture(source, stack, source_sha256="source", retain=retain)
        skill.write_text("later version")
        assert (snapshot.directory / "sample" / "SKILL.md").read_text() == "branch version"
        assert json.loads(snapshot.manifest_path.read_text()) == hash_skill_files(snapshot.directory)
        restored = SkillSnapshot.restore(
            snapshot.archive_path,
            stack,
            expected_sha256=snapshot.sha256,
            source_sha256=snapshot.source_sha256,
            retain=retain,
        )
        assert restored.sha256 == snapshot.sha256
        assert (restored.directory / "sample" / "SKILL.md").read_text() == "branch version"
        with pytest.raises(RuntimeError, match="recorded hash"):
            SkillSnapshot.restore(
                snapshot.archive_path, stack, expected_sha256="0" * 64, source_sha256=snapshot.source_sha256
            )
    assert (snapshot.directory / "sample" / "SKILL.md").is_file() is retain
    assert (restored.directory / "sample" / "SKILL.md").is_file() is retain


def test_skill_verification_rejects_stale_native_copies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = [tmp_path / name for name in ("plugin", "claude", "codex")]
    for index, root in enumerate(roots):
        skill = root / "sample" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("branch version" if index == 0 else "image version")
    expected = hash_skill_files(roots[0])
    with pytest.raises(RuntimeError, match="snapshot mismatch"):
        verify_skill_files(expected, [str(root) for root in roots])
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(expected))
    monkeypatch.setenv(ENV_EVAL_SKILLS_MANIFEST, str(manifest))
    sandbox = MagicMock()
    sandbox.config.environment_variables = {}
    sandbox.write_file.return_value.exit_code = 0
    sandbox.execute_in_task_filesystem.return_value = SimpleNamespace(
        exit_code=1, stdout="", stderr="Eval skill snapshot mismatch"
    )
    with pytest.raises(ProcessTaskFatalError, match="Eval skill verification failed") as failure:
        verify_eval_skills(sandbox)
    assert failure.value.non_retryable
    for root in roots[1:]:
        (root / "sample" / "SKILL.md").write_text("branch version")
    verify_skill_files(expected, [str(root) for root in roots])


@pytest.mark.parametrize("disabled", [False, True])
def test_skill_verification_uses_task_filesystem_and_running_container_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disabled: bool
) -> None:
    root = tmp_path / "agent-home"
    skill = root / "sample" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("branch version")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(hash_skill_files(root)))
    if disabled:
        skill.unlink()
    monkeypatch.setenv(ENV_EVAL_SKILLS_MANIFEST, str(manifest))
    monkeypatch.setattr("products.tasks.backend.logic.services.local_skills.BUNDLED_SKILLS_PATHS", (str(root),))
    sandbox = MagicMock()
    sandbox.config.environment_variables = {}
    sandbox.write_file.return_value.exit_code = 0

    def execute_in_task_filesystem(command: str, timeout_seconds: int) -> SimpleNamespace:
        target, payload = sandbox.write_file.call_args.args
        assert target.startswith("/opt/posthog/")
        program = tmp_path / "verification.py"
        program.write_bytes(payload)
        result = subprocess.run(
            ["python3", str(program)],
            env={**os.environ, "POSTHOG_CODE_DISABLE_BUNDLED_SKILLS": "1" if disabled else "0"},
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        return SimpleNamespace(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

    sandbox.execute_in_task_filesystem.side_effect = execute_in_task_filesystem
    verify_eval_skills(sandbox)
    sandbox.execute.assert_not_called()


def test_skill_source_fingerprint_detects_schema_edits_outside_skill_directories(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    schema = tmp_path / "schema.py"
    schema.write_text("version = 1\n")
    subprocess.run(["git", "add", "schema.py"], cwd=tmp_path, check=True)
    original = SkillSnapshot.source_fingerprint(tmp_path, "skills")
    schema.write_text("version = 2\n")
    changed = SkillSnapshot.source_fingerprint(tmp_path, "skills")
    assert changed != original
    (tmp_path / "new_schema.py").write_text("version = 3\n")
    assert SkillSnapshot.source_fingerprint(tmp_path, "skills") != changed


def test_eval_skill_population_uses_the_snapshot_instead_of_the_shared_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = tmp_path / "snapshot"
    shared = tmp_path / "products/posthog_ai/dist/skills"
    for root, content in ((snapshot, "snapshot version"), (shared, "shared build version")):
        skill = root / "sample" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(content)
    monkeypatch.setenv(ENV_EVAL_SKILLS_MANIFEST, "manifest.json")
    monkeypatch.setenv(ENV_LOCAL_SKILLS_HOST_PATH, str(snapshot))
    destination = tmp_path / "modal-build"
    populate_skills_directory(destination, base_dir=tmp_path)
    assert (destination / "sample" / "SKILL.md").read_text() == "snapshot version"


def test_package_local_skills_archive_is_deterministic_and_excludes_cache_markers(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "sample"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Sample\n")
    (skills_dir / ".build-hash").write_text("cache")
    hidden_dir = skills_dir / ".cache"
    hidden_dir.mkdir()
    (hidden_dir / "state").write_text("cache")

    first = package_local_skills_archive(skills_dir, tmp_path / "first.zip")
    second = package_local_skills_archive(skills_dir, tmp_path / "second.zip")

    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert archive.namelist() == ["sample/SKILL.md"]


@pytest.mark.parametrize(
    "exec_skills_enabled,skill_archive_url,expected_flag_value",
    [
        (True, "http://localhost:18788/skills.zip?v=abc", True),
        (False, None, False),
    ],
)
def test_start_mcp_server_isolates_the_selected_skill_delivery(
    tmp_path: Path,
    exec_skills_enabled: bool,
    skill_archive_url: str | None,
    expected_flag_value: bool,
) -> None:
    mcp_dir = tmp_path / "services" / "mcp"
    (mcp_dir / "node_modules").mkdir(parents=True)
    stop = MagicMock()

    with (
        patch.dict(
            os.environ,
            {
                "POSTHOG_MCP_SKILLS_URL": "https://stale.example/skills.zip",
                "POSTHOG_MCP_LOCAL_SKILLS_URL": "https://local.example/skills.zip",
                "POSTHOG_MCP_SKILLS_SHA256": "stale",
                "EVAL_MCP_FLAG_OVERRIDES": json.dumps(
                    {"a-run-flag": "its-variant", "mcp-exec-skills": not expected_flag_value}
                ),
            },
        ),
        patch("products.posthog_ai.eval_harness.harness.services.settings.BASE_DIR", tmp_path),
        patch(
            "products.posthog_ai.eval_harness.harness.services.LONG_LIVED_SUBPROCESSES.start",
            return_value=(MagicMock(), stop),
        ) as start,
    ):
        result = start_mcp_server(
            "http://localhost:18000",
            skill_archive_url,
            exec_skills_enabled=exec_skills_enabled,
            skill_archive_sha256="a" * 64 if exec_skills_enabled else None,
        )

    env = start.call_args.kwargs["env"]
    overrides = json.loads(env["FEATURE_FLAG_OVERRIDES"])
    assert overrides["a-run-flag"] == "its-variant"
    # A run's own overrides must not undo the skill delivery the run was started with.
    assert overrides["mcp-exec-skills"] is expected_flag_value
    assert start.call_args.kwargs.get("readiness_timeout", 30) == (120 if exec_skills_enabled else 30)
    # The skill delivery switch must not displace the overrides every eval run relies on.
    assert overrides["dashboard-widgets"] is True
    assert overrides["notebook-app-builder"] is True
    assert overrides[AI_VISIBILITY_ACCESS_FLAG] is True
    assert overrides["mcp-guidance-error-tracking-sd-activation"] is True
    if skill_archive_url is None:
        assert "POSTHOG_MCP_SKILLS_URL" not in env
        assert "POSTHOG_MCP_SKILLS_SHA256" not in env
    else:
        assert env["POSTHOG_MCP_SKILLS_URL"] == skill_archive_url
        assert env["POSTHOG_MCP_SKILLS_SHA256"] == "a" * 64
    assert "POSTHOG_MCP_LOCAL_SKILLS_URL" not in env
    assert result is stop


@pytest.mark.parametrize("raw", ["{not json", '["a-flag"]', '{"a-flag": 1}'])
def test_run_mcp_flag_overrides_rejects_a_malformed_value(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("EVAL_MCP_FLAG_OVERRIDES", raw)

    with pytest.raises(ValueError, match="EVAL_MCP_FLAG_OVERRIDES"):
        run_mcp_flag_overrides()


EVAL_REDIS_URL = f"redis://:run-password@127.0.0.1:{FLAGS_SERVICE_REDIS_PORT}/0"


def _start_flags_service(tmp_path: Path, environ: dict[str, str], start_return):
    stop_redis = MagicMock()
    eval_database = SimpleNamespace(
        settings_dict={
            "USER": "posthog",
            "PASSWORD": "p@ss word",
            "HOST": "db",
            "PORT": "5432",
            "NAME": "test_posthog_ai_eval",
        }
    )
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, environ, clear=True))
        stack.enter_context(patch("products.posthog_ai.eval_harness.harness.services.settings.BASE_DIR", tmp_path))
        stack.enter_context(
            patch("products.posthog_ai.eval_harness.harness.services.settings.INTERNAL_REQUEST_TOKEN", "run-token")
        )
        stack.enter_context(
            patch("products.posthog_ai.eval_harness.harness.services.connections", {"default": eval_database})
        )
        stack.enter_context(
            patch(
                "products.posthog_ai.eval_harness.harness.services.start_flags_service_redis",
                return_value=(EVAL_REDIS_URL, stop_redis),
            )
        )
        start = stack.enter_context(
            patch(
                "products.posthog_ai.eval_harness.harness.services.LONG_LIVED_SUBPROCESSES.start",
                return_value=start_return,
            )
        )
        wait_for_ready = stack.enter_context(
            patch("products.posthog_ai.eval_harness.harness.services._wait_for_http_ready")
        )
        result = services.start_flags_service()
    return result, start, wait_for_ready, stop_redis


def test_flags_service_reads_only_the_eval_databases_and_its_own_redis(tmp_path: Path) -> None:
    stop_service = MagicMock()

    result, start, wait_for_ready, stop_redis = _start_flags_service(
        tmp_path,
        {
            "PATH": "/usr/bin",
            "PERSONS_DB_WRITER_URL": "postgres://posthog@db:5432/test_posthog_ai_eval_persons",
            "FLAGS_REDIS_URL": "redis://redis7:6379/1",
            "BEHAVIORAL_COHORTS_READ_DATABASE_URL": "postgres://posthog@db:5432/behavioral_cohorts",
            "FLAGS_LOG_BODIES_TEAMS": "all",
            "QUOTA_LIMITING_REDIS_URL": "redis://redis7:6379/2",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317",
            "AWS_PROFILE": "a-real-profile",
            "AWS_SESSION_TOKEN": "a-real-session",
        },
        (MagicMock(), stop_service),
    )

    env = start.call_args.kwargs["env"]
    assert start.call_args.kwargs["port"] == FLAGS_SERVICE_PORT
    assert env["ADDRESS"] == f"127.0.0.1:{FLAGS_SERVICE_PORT}"
    assert env["PATH"] == "/usr/bin"
    assert env["READ_DATABASE_URL"] == "postgres://posthog:p%40ss%20word@db:5432/test_posthog_ai_eval"
    assert env["WRITE_DATABASE_URL"] == env["READ_DATABASE_URL"]
    assert env["PERSONS_READ_DATABASE_URL"] == "postgres://posthog@db:5432/test_posthog_ai_eval_persons"
    assert env["PERSONS_WRITE_DATABASE_URL"] == env["PERSONS_READ_DATABASE_URL"]
    assert env["BEHAVIORAL_COHORTS_READ_DATABASE_URL"] == ""
    assert {
        env["REDIS_URL"],
        env["REDIS_READER_URL"],
        env["FLAGS_REDIS_URL"],
        env["FLAGS_REDIS_READER_URL"],
    } == {EVAL_REDIS_URL}
    assert env["COOKIELESS_DISABLED"] == "true"
    assert env["OBJECT_STORAGE_ENDPOINT"] == services.FLAGS_SERVICE_UNREACHABLE_S3_ENDPOINT
    assert env["OBJECT_STORAGE_BUCKET"] != settings.OBJECT_STORAGE_BUCKET
    assert env["AWS_ACCESS_KEY_ID"] != settings.OBJECT_STORAGE_ACCESS_KEY_ID
    assert env["RUST_LOG"] == "info,feature_flags::flags_body_log=off"
    for inherited in (
        "FLAGS_LOG_BODIES_TEAMS",
        "QUOTA_LIMITING_REDIS_URL",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "AWS_PROFILE",
        "AWS_SESSION_TOKEN",
        "PERSONS_DB_WRITER_URL",
    ):
        assert inherited not in env
    assert env["INTERNAL_REQUEST_TOKEN"] == "run-token"
    assert wait_for_ready.call_args.args[1] == f"http://127.0.0.1:{FLAGS_SERVICE_PORT}/_readiness"

    stop_service.assert_not_called()
    stop_redis.assert_not_called()
    result()
    stop_service.assert_called_once()
    stop_redis.assert_called_once()


def test_flags_service_redis_keeps_its_password_out_of_the_command(tmp_path: Path) -> None:
    stop = MagicMock()
    with (
        patch.dict(os.environ, {"PATH": "/usr/bin", "DOCKER_CONTEXT": "orbstack", "SECRET_KEY": "dev"}, clear=True),
        patch("products.posthog_ai.eval_harness.harness.services.settings.BASE_DIR", tmp_path),
        patch("products.posthog_ai.eval_harness.harness.services.secrets.token_urlsafe", return_value="run-password"),
        patch(
            "products.posthog_ai.eval_harness.harness.services.subprocess.run",
            side_effect=lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, "", ""),
        ) as docker,
        patch(
            "products.posthog_ai.eval_harness.harness.services.LONG_LIVED_SUBPROCESSES.start",
            return_value=(MagicMock(), stop),
        ) as start,
        patch("products.posthog_ai.eval_harness.harness.services._wait_for_redis_ready") as wait_for_redis,
    ):
        url, result = services.start_flags_service_redis()

    cmd = start.call_args.kwargs["cmd"]
    env = start.call_args.kwargs["env"]
    assert docker.call_args_list[0].args[0] == ["docker", "rm", "--force", services.FLAGS_SERVICE_REDIS_CONTAINER]
    assert "run-password" not in " ".join(cmd)
    assert cmd[cmd.index("--network") + 1] == services.FLAGS_SERVICE_REDIS_NETWORK
    assert f"127.0.0.1:{FLAGS_SERVICE_REDIS_PORT}:6379" in cmd
    assert env == {"PATH": "/usr/bin", "DOCKER_CONTEXT": "orbstack", "REDIS_PASSWORD": "run-password"}
    assert url == f"redis://:run-password@127.0.0.1:{FLAGS_SERVICE_REDIS_PORT}/0"
    assert wait_for_redis.call_args.args[0] == url
    assert result is stop


def test_flags_service_redis_reads_its_password_from_stdin(tmp_path: Path) -> None:
    fake_redis = tmp_path / "redis-server"
    fake_redis.write_text('#!/bin/sh\necho "args: $*"\necho "stdin: $(cat)"\n')
    fake_redis.chmod(0o755)

    shell = subprocess.run(
        ["sh", "-c", services.FLAGS_SERVICE_REDIS_SCRIPT],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "REDIS_PASSWORD": "run-password"},
        capture_output=True,
        text=True,
        check=True,
    )

    args_line, stdin_line = shell.stdout.splitlines()
    assert "run-password" not in args_line
    assert args_line.endswith(" -")
    assert stdin_line == "stdin: requirepass run-password"


@pytest.mark.parametrize(
    "inspect_code, create_code, create_stderr, creates",
    [
        (0, 0, "", False),
        (1, 0, "", True),
        (1, 1, "network with name posthog-ai-eval-flags-redis already exists", True),
    ],
    ids=["exists", "missing", "created_by_another_run"],
)
def test_flags_service_redis_network_is_created_when_missing(
    inspect_code: int, create_code: int, create_stderr: str, creates: bool
) -> None:
    def docker(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        code, stderr = (inspect_code, "") if cmd[2] == "inspect" else (create_code, create_stderr)
        return subprocess.CompletedProcess(cmd, code, "", stderr)

    with patch("products.posthog_ai.eval_harness.harness.services.subprocess.run", side_effect=docker) as run:
        services._ensure_docker_network("eval-net", {})

    create = ["docker", "network", "create", "--driver", "bridge", "eval-net"]
    assert (create in [call.args[0] for call in run.call_args_list]) is creates


def test_flags_service_redis_network_that_cannot_be_created_stops_startup() -> None:
    with (
        patch(
            "products.posthog_ai.eval_harness.harness.services.subprocess.run",
            side_effect=lambda cmd, **_: subprocess.CompletedProcess(cmd, 1, "", "permission denied"),
        ),
        pytest.raises(SubprocessStartupError, match="permission denied"),
    ):
        services._ensure_docker_network("eval-net", {})


def test_flags_service_redis_that_never_answers_is_stopped(tmp_path: Path) -> None:
    stop = MagicMock()
    with (
        patch("products.posthog_ai.eval_harness.harness.services.settings.BASE_DIR", tmp_path),
        patch("products.posthog_ai.eval_harness.harness.services.subprocess.run"),
        patch("products.posthog_ai.eval_harness.harness.services._ensure_docker_network"),
        patch(
            "products.posthog_ai.eval_harness.harness.services.LONG_LIVED_SUBPROCESSES.start",
            return_value=(MagicMock(), stop),
        ),
        patch(
            "products.posthog_ai.eval_harness.harness.services._wait_for_redis_ready",
            side_effect=SubprocessStartupError("no PING"),
        ),
        pytest.raises(SubprocessStartupError, match="no PING"),
    ):
        services.start_flags_service_redis()

    stop.assert_called_once()


def test_wait_for_redis_ready_retries_until_ping_answers() -> None:
    client = MagicMock()
    client.ping.side_effect = [RedisConnectionError("refused"), RedisTimeoutError("slow"), True]
    with (
        patch("products.posthog_ai.eval_harness.harness.services.redis.Redis.from_url", return_value=client),
        patch("products.posthog_ai.eval_harness.harness.services.time.sleep"),
    ):
        services._wait_for_redis_ready("redis://:pw@127.0.0.1:1/0", timeout_seconds=5)

    assert client.ping.call_count == 3
    client.close.assert_called_once()


@pytest.mark.parametrize("process_exited", [True, False], ids=["exits_during_setup", "never_ready"])
def test_flags_service_that_never_gets_ready_is_stopped(
    tmp_path: Path, requests_mock: requests_mock.Mocker, process_exited: bool
) -> None:
    stop = MagicMock()
    stop_redis = MagicMock()
    process = MagicMock(returncode=1)
    process.poll.return_value = 1 if process_exited else None
    requests_mock.get(f"http://127.0.0.1:{FLAGS_SERVICE_PORT}/_readiness", status_code=503, text="not ready")

    with (
        patch.dict(os.environ, {"PERSONS_DB_WRITER_URL": "postgres://posthog@db:5432/test_posthog_ai_eval_persons"}),
        patch("products.posthog_ai.eval_harness.harness.services.settings.BASE_DIR", tmp_path),
        patch(
            "products.posthog_ai.eval_harness.harness.services.connections",
            {"default": SimpleNamespace(settings_dict={"NAME": "test_posthog_ai_eval"})},
        ),
        patch(
            "products.posthog_ai.eval_harness.harness.services.start_flags_service_redis",
            return_value=(EVAL_REDIS_URL, stop_redis),
        ),
        patch(
            "products.posthog_ai.eval_harness.harness.services.LONG_LIVED_SUBPROCESSES.start",
            return_value=(process, stop),
        ),
        patch("products.posthog_ai.eval_harness.harness.services.FLAGS_SERVICE_READY_TIMEOUT_SECONDS", 0.05),
        patch("products.posthog_ai.eval_harness.harness.services.time.sleep"),
        pytest.raises(SubprocessStartupError, match="exited with code 1" if process_exited else "did not become ready"),
    ):
        services.start_flags_service()

    stop.assert_called_once()
    stop_redis.assert_called_once()


@pytest.mark.parametrize("failures,retries,recovers", [(1, 2, True), (3, 2, False), (1, 0, False)])
def test_service_readiness_retries_stop_each_failed_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failures: int,
    retries: int,
    recovers: bool,
) -> None:
    manager = LongLivedSubprocessManager()
    manager.startup_retries = retries
    processes: list[MagicMock] = []
    stopped: list[MagicMock] = []

    def spawn(*_args: object, **_kwargs: object) -> MagicMock:
        assert stopped == processes
        process = MagicMock(pid=len(processes) + 1)
        process.poll.return_value = None
        processes.append(process)
        return process

    monkeypatch.setattr(long_lived_subprocess.subprocess, "Popen", spawn)
    clock = itertools.count()
    monkeypatch.setattr(long_lived_subprocess.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(long_lived_subprocess.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(manager, "_stop_stale_managed_process", lambda **_kwargs: None)
    monkeypatch.setattr(manager, "_fail_if_port_bound", lambda *_args: None)
    monkeypatch.setattr(manager, "_pipe_output", lambda *_args: None)
    monkeypatch.setattr(manager, "_write_pid_file", lambda **_kwargs: None)
    monkeypatch.setattr(manager, "_remove_pid_file", lambda _port: None)
    monkeypatch.setattr(manager, "_stop_process_group", stopped.append)
    socket = MagicMock()
    monkeypatch.setattr(
        long_lived_subprocess.socket,
        "create_connection",
        MagicMock(side_effect=[OSError("Not ready")] * failures + [socket]),
    )
    start = partial(
        manager.start,
        name="test service",
        port=12345,
        cmd=["fake-service"],
        cwd=tmp_path,
        env={},
        log_prefix="test",
        readiness_timeout=2,
    )
    if recovers:
        process, stop = start()
        assert process is processes[-1]
        assert len(processes) == failures + 1
        stop()
        socket.close.assert_called_once()
    else:
        with pytest.raises(SubprocessReadinessTimeout):
            start()
        assert len(processes) == retries + 1
    assert stopped == processes
    assert manager._stops == []


@pytest.mark.parametrize(
    "error", [SubprocessStartupError("Port in use"), FileNotFoundError("Missing executable"), KeyboardInterrupt()]
)
def test_service_startup_does_not_retry_permanent_errors_or_interrupts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: BaseException
) -> None:
    manager = LongLivedSubprocessManager()
    start = MagicMock(side_effect=error)
    monkeypatch.setattr(manager, "_start_once", start)
    with pytest.raises(type(error)):
        manager.start(name="test service", port=12345, cmd=["fake-service"], cwd=tmp_path, env={}, log_prefix="test")
    assert start.call_count == 1


@pytest.mark.parametrize(
    "line, expected",
    [
        (
            '{"message":"Failed to create Redis client for URL redis://:run-password@127.0.0.1:16379/0"}',
            '{"message":"Failed to create Redis client for URL redis://***@127.0.0.1:16379/0"}',
        ),
        ("postgres://posthog:p%40ss@localhost:5432/test", "postgres://***@localhost:5432/test"),
        ("writer: redis://127.0.0.1:16379/0", "writer: redis://127.0.0.1:16379/0"),
        ("alerts go to team@example.com", "alerts go to team@example.com"),
    ],
    ids=["json_redis_url", "postgres_url", "url_without_credentials", "email"],
)
def test_url_credentials_are_redacted(line: str, expected: str) -> None:
    assert redact_url_credentials(line) == expected


def test_support_subprocess_logs_hide_url_credentials(caplog: pytest.LogCaptureFixture) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "print('Failed to connect to redis://:run-password@127.0.0.1:16379/0')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    expected = "[feature-flags] Failed to connect to redis://***@127.0.0.1:16379/0"
    with caplog.at_level(logging.INFO, logger=long_lived_subprocess.__name__):
        LongLivedSubprocessManager()._pipe_output(proc, "feature-flags")
        proc.wait(timeout=10)
        deadline = time.monotonic() + 10
        while expected not in caplog.messages and time.monotonic() < deadline:
            time.sleep(0.01)

    assert expected in caplog.messages
    assert not any("run-password" in message for message in caplog.messages)


@pytest.mark.parametrize("credit_status", [200, 503])
def test_gateway_provisioning_requires_test_credits(requests_mock: requests_mock.Mocker, credit_status: int) -> None:
    base_url = "http://localhost:18080"
    org_id = "0190b3a1-1111-7000-8000-000000000001"
    credits = requests_mock.post(f"{base_url}/internal/accounts/{org_id}/credits", status_code=credit_status, json={})
    requests_mock.get(f"{base_url}/v1/models", json={"data": [{"id": "test-model"}]})
    requests_mock.post(f"{base_url}/v1/tokens", json={"token": "phe_test"})

    with (
        patch("products.posthog_ai.eval_harness.harness.services.call_command"),
        patch("products.posthog_ai.eval_harness.harness.services._team_organization_id", return_value=org_id),
    ):
        if credit_status == 200:
            assert provision_ai_gateway_mint_key(42, agent_model="test-model").startswith("phs_")
        else:
            with pytest.raises(SubprocessStartupError, match="refused eval test credits: HTTP 503"):
                provision_ai_gateway_mint_key(42, agent_model="test-model")

    assert credits.last_request is not None
    assert credits.last_request.json() == {"amount_usd": "10000", "reason": "Local eval test credits"}
    assert credits.last_request.headers["Idempotency-Key"] != credits.last_request.headers["Authorization"]


@pytest.mark.parametrize("relative_path", ["gateway", "./gateway"])
def test_gateway_build_from_relative_clone_creates_the_binary_used_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_path: str
) -> None:
    repo = tmp_path / "gateway"
    (repo / "cmd" / "gateway").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AI_GATEWAY_REPO", relative_path)
    monkeypatch.setattr(services.shutil, "which", lambda _name: "/go")

    def build(cmd: list[str], *, cwd: Path, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        output = cwd / cmd[cmd.index("-o") + 1]
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("binary")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(services.subprocess, "run", build)
    ensure_ai_gateway_binary()

    assert (repo / ".run" / "eval-gateway").read_text() == "binary"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type", [None, InterfaceError, OperationalError, RedisConnectionError, RedisTimeoutError]
)
async def test_gateway_mint_credential_is_renewed_without_rotating_the_key(
    monkeypatch: pytest.MonkeyPatch, error_type: type[Exception] | None
) -> None:
    loop = asyncio.get_running_loop()
    refreshed = asyncio.Event()
    parked = asyncio.Event()
    intervals: list[float] = []
    keys: list[str] = []
    attempts = 0

    async def tick(seconds: float) -> None:
        intervals.append(seconds)
        if len(intervals) > (2 if error_type else 1):
            await parked.wait()

    def command(name: str, *args: str, **_kwargs: object) -> None:
        nonlocal attempts
        if name == "setup_local_gateway_credential":
            attempts += 1
            if attempts == 1 and error_type:
                raise error_type("temporary connection failure")
            keys.append(args[args.index("--phs") + 1])
            loop.call_soon_threadsafe(refreshed.set)

    monkeypatch.setattr(services.asyncio, "sleep", tick)
    monkeypatch.setattr(services, "call_command", command)
    async with maintain_ai_gateway_mint_key(42, "phs_test"):
        await asyncio.wait_for(refreshed.wait(), timeout=5)

    assert keys == ["phs_test"]
    assert intervals[0] < services.GATEWAY_CREDENTIAL_SECRET_KEY_CACHE_TTL
    if error_type:
        assert intervals[1] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [OperationalError, RedisConnectionError, ValueError])
async def test_gateway_mint_credential_refresh_stops_at_expiry_or_permanent_failure(
    monkeypatch: pytest.MonkeyPatch, error_type: type[Exception]
) -> None:
    now = 0.0
    intervals: list[float] = []

    async def tick(seconds: float) -> None:
        nonlocal now
        intervals.append(seconds)
        now += seconds

    monkeypatch.setattr(services, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(services.asyncio, "sleep", tick)
    monkeypatch.setattr(services, "GATEWAY_CREDENTIAL_SECRET_KEY_CACHE_TTL", 10)
    monkeypatch.setattr(services, "AI_GATEWAY_CREDENTIAL_REFRESH_SECONDS", 3)
    monkeypatch.setattr(services, "refresh_ai_gateway_mint_key", MagicMock(side_effect=error_type("refresh failed")))

    with pytest.raises(ExceptionGroup) as failure:
        async with maintain_ai_gateway_mint_key(42, "phs_test"):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=5)

    assert isinstance(failure.value.exceptions[0], error_type)
    assert intervals == ([3] if error_type is ValueError else [3, 1, 2, 4])
