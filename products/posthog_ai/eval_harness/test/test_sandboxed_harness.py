from __future__ import annotations

import os
import sys
import asyncio
import tempfile
import threading
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import UUID

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import requests
from parameterized import parameterized

from products.posthog_ai.backend.task_profiles import POSTHOG_AI
from products.posthog_ai.eval_harness import runner
from products.posthog_ai.eval_harness.config import AgentArtifacts, SandboxedEvalCase
from products.posthog_ai.eval_harness.engines.types import AggregateScore, EvalSummary
from products.posthog_ai.eval_harness.harness import lifecycle
from products.posthog_ai.eval_harness.harness.cli import UNBOUNDED_SANDBOXES, SkillDelivery, parse_args
from products.posthog_ai.eval_harness.harness.context import EvalContext
from products.posthog_ai.eval_harness.harness.discovery import EvalSuite
from products.posthog_ai.eval_harness.harness.lifecycle import SandboxedEvalHarness
from products.posthog_ai.eval_harness.harness.live_server import EvalLiveServer
from products.posthog_ai.eval_harness.harness.providers import (
    DockerProviderStrategy,
    ModalProviderStrategy,
    SandboxProviderStrategy,
)
from products.posthog_ai.eval_harness.harness.reporting import ProgressReporter
from products.tasks.backend.facade.agents import (
    CustomPromptSandboxContext,
    MultiTurnSession,
    TurnPollResult,
    TurnPollTimeout,
)
from products.tasks.backend.facade.contracts import AgentTaskRunDTO
from products.tasks.backend.facade.sandbox import ExecutionResult, SandboxOutputTooLarge
from products.tasks.backend.logic.services import custom_prompt_internals
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import TaskProcessingContext
from products.tasks.backend.temporal.process_task.utils import mcp_exec_skills_env_vars


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.email=agent@example.com", "-c", "user.name=agent", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )
    return result.stdout.strip()


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


class _FakeWorkflowHandle:
    def __init__(self, *, complete_on_signal: bool, complete_on_cancel: bool = False) -> None:
        self.complete_on_signal = complete_on_signal
        self.complete_on_cancel = complete_on_cancel
        self.signal_received = asyncio.Event()
        self.terminal = asyncio.Event()
        self.signals: list[list[str | None]] = []
        self.cancelled = False

    async def signal(self, _signal: object, *, args: list[str | None]) -> None:
        self.signals.append(args)
        self.signal_received.set()
        if self.complete_on_signal:
            self.terminal.set()

    async def result(self) -> None:
        await self.terminal.wait()

    async def cancel(self) -> None:
        self.cancelled = True
        if self.complete_on_cancel:
            self.terminal.set()


class _Provider(SandboxProviderStrategy):
    name = "docker"
    default_max_sandboxes = 1

    def __init__(self) -> None:
        super().__init__()
        self.cleaned_task_ids: list[str] = []

    def preflight(self) -> None:
        return None

    def settings_overrides(self) -> dict[str, object]:
        return {}

    def cleanup_case(self, task_id: str) -> None:
        self.cleaned_task_ids.append(task_id)


_TASK_ID = UUID("00000000-0000-0000-0000-000000000001")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "system_prompt",
    [None, {"type": "preset", "preset": "claude_code", "append": "Test surface instructions"}],
)
async def test_surface_prompt_reaches_task_run_state(
    monkeypatch: pytest.MonkeyPatch, system_prompt: dict[str, str] | None
) -> None:
    task = MagicMock(id=_TASK_ID, team_id=25)
    task.latest_run = MagicMock(id=UUID("00000000-0000-0000-0000-000000000002"))
    create = MagicMock(return_value=task)
    monkeypatch.setattr(custom_prompt_internals.Team.objects, "get", MagicMock(return_value=MagicMock(id=25)))
    monkeypatch.setattr(custom_prompt_internals.Task, "create_and_run", create)

    await runner.create_task_and_trigger(
        "prompt", CustomPromptSandboxContext(team_id=25, user_id=26, system_prompt=system_prompt), profile=POSTHOG_AI
    )

    assert create.call_args.kwargs["extra_run_state"] == (
        {"systemPrompt": system_prompt} if system_prompt is not None else {}
    )


def _patch_runner_boundaries(monkeypatch: pytest.MonkeyPatch, handle: _FakeWorkflowHandle, poll: AsyncMock) -> None:
    task_run = AgentTaskRunDTO(
        task_id=_TASK_ID,
        run_id=UUID("00000000-0000-0000-0000-000000000002"),
        team_id=25,
        workflow_id="eval-task-workflow",
    )
    client = SimpleNamespace(get_workflow_handle=lambda _workflow_id: handle)
    monkeypatch.setattr(runner, "create_task_and_trigger", AsyncMock(return_value=task_run))
    monkeypatch.setattr(runner, "async_connect", AsyncMock(return_value=client))
    monkeypatch.setattr(runner, "poll_for_turn", poll)
    monkeypatch.setattr(runner, "get_task_run", lambda *_args, **_kwargs: None)


def test_eval_live_server_routes_event_ingest_through_asgi() -> None:
    with (
        patch("posthog.asgi._ensure_post_fork_init"),
        patch("posthog.utils.initialize_self_capture_api_token", new=AsyncMock()),
    ):
        server = EvalLiveServer(port=0)
        try:
            response = requests.post(
                f"{server.url}/api/projects/25/tasks/task-id/runs/run-id/event_stream/",
                timeout=5,
            )
        finally:
            server.stop()

    assert response.status_code == 401
    assert response.json() == {"error": "Missing authorization bearer token"}


def test_setup_django_disables_self_capture_before_settings_load() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from products.posthog_ai.eval_harness.harness.django_env import setup_django\n"
                "setup_django()\n"
                "from django.conf import settings\n"
                "assert settings.SELF_CAPTURE is False\n"
            ),
        ],
        cwd=Path(__file__).resolve().parents[4],
        env={**os.environ, "SELF_CAPTURE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr


@parameterized.expand([(0,), (-1,)])
def test_parse_args_rejects_non_positive_case_timeout(case_timeout: int) -> None:
    with pytest.raises(SystemExit) as error:
        parse_args(["--case-timeout", str(case_timeout)])

    assert error.value.code == 2


@pytest.mark.parametrize(
    ("environment", "argv", "setup", "sandboxes"),
    [
        ({}, [], 1, 4),
        ({}, ["--provider", "modal"], 1, UNBOUNDED_SANDBOXES),
        ({"CI": ""}, ["--provider", "modal"], 4, UNBOUNDED_SANDBOXES),
        ({"CODER": "true"}, [], 2, 4),
        ({"CODER_WORKSPACE_ID": "workspace", "CI": "true"}, ["--provider", "modal"], 2, 12),
        ({"CODER": "true"}, ["--provider", "modal", "--team-setup-concurrency", "3", "--max-sandboxes", "6"], 3, 6),
    ],
)
def test_parse_args_resolves_concurrency(
    environment: dict[str, str], argv: list[str], setup: int, sandboxes: int
) -> None:
    with patch.dict(os.environ, environment, clear=True):
        options = parse_args(argv)

    assert options.team_setup_concurrency == setup
    assert options.max_sandboxes == sandboxes
    assert ("--team-setup-concurrency" in options.sandbox_flags_set) == ("--team-setup-concurrency" in argv)


@pytest.mark.parametrize("value", ["0", "-1"])
def test_parse_args_rejects_non_positive_team_setup_concurrency(value: str) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--team-setup-concurrency", value])


@pytest.mark.parametrize(
    "outcome, fail_under, score, expected_exit_code",
    [
        pytest.param("case_error", None, 1.0, 1, id="case_error_without_gate"),
        pytest.param("engine_error", None, 1.0, 1, id="engine_error_without_gate"),
        pytest.param("both_errors", 0.5, 1.0, 1, id="errors_with_passing_gate"),
        pytest.param("case_error", 1.0, 1.0, 1, id="case_error_with_perfect_score"),
        pytest.param("crash", None, 1.0, 1, id="suite_crash"),
        pytest.param("ok", None, 0.0, 0, id="low_score_without_gate"),
        pytest.param("ok", 0.5, 0.5, 0, id="score_meets_gate"),
        pytest.param("ok", 0.5, 0.0, 1, id="score_below_gate"),
        pytest.param("ok", 0.5, None, 1, id="no_scores_with_gate"),
        pytest.param("timeout", None, 0.0, 0, id="timeout_without_gate"),
        pytest.param("timeout", 0.5, 0.0, 1, id="timeout_below_gate"),
        pytest.param("check", None, None, 0, id="configuration_check_only"),
    ],
)
def test_eval_run_exit_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: Literal["ok", "case_error", "engine_error", "both_errors", "timeout", "crash", "check"],
    fail_under: float | None,
    score: float | None,
    expected_exit_code: int,
) -> None:
    monkeypatch.delenv("EXPORT_EVAL_RESULTS", raising=False)

    async def suite(ctx: EvalContext) -> None:
        assert outcome != "check", "Configuration checks must not execute cases"
        if outcome == "crash":
            raise RuntimeError("Synthetic suite failure")
        await ctx.reporter.case_done("experiment", "completed-case", duration_seconds=1.0)
        if outcome in {"case_error", "both_errors", "timeout"}:
            await ctx.reporter.case_done(
                "experiment",
                "failed-case",
                duration_seconds=1.0,
                status="timeout" if outcome == "timeout" else "error",
            )
        await ctx.reporter.record_summary(
            "experiment",
            EvalSummary(
                engine_name="Braintrust",
                experiment_name="experiment",
                scores={"score": AggregateScore("score", score)} if score is not None else {},
            ),
            error_count=1 if outcome in {"engine_error", "both_errors"} else 0,
        )

    monkeypatch.setattr(
        lifecycle,
        "discover_suites",
        lambda _selectors: [EvalSuite(domain="test", module_name="exit_status", fn_name="suite", fn=suite)],
    )
    monkeypatch.setattr(lifecycle, "infra_union", lambda _kinds: frozenset())
    monkeypatch.setattr(lifecycle, "validate_eval_env", lambda *_args, **_kwargs: None)
    bootstrap = MagicMock()
    monkeypatch.setattr(SandboxedEvalHarness, "_bootstrap", bootstrap)
    args = [] if fail_under is None else ["--fail-under", str(fail_under)]
    if outcome == "check":
        args.append("--check")

    assert SandboxedEvalHarness(parse_args(args)).run() == expected_exit_code
    output = capsys.readouterr().out
    if outcome == "check":
        bootstrap.assert_not_called()
        assert "SUITE START" not in output
    else:
        assert f"Status: {'PASS' if expected_exit_code == 0 else 'FAIL'}" in output


def test_eval_run_rejects_overwriting_its_snapshot_input(tmp_path: Path) -> None:
    report = tmp_path / "results.json"
    report.write_text('{"saved": true}')
    harness = SandboxedEvalHarness(parse_args(["--skill-snapshot-report", str(report), "--results-file", str(report)]))

    with pytest.raises(lifecycle.PreflightError, match="must use different paths"):
        harness.run()

    assert report.read_text() == '{"saved": true}'


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["bundled", "exec"])
@pytest.mark.parametrize("origin", ["eval", "slack", None])
async def test_eval_run_preserves_bundled_skills_unless_exec_is_selected(
    delivery: SkillDelivery, origin: str | None
) -> None:
    harness = SandboxedEvalHarness(parse_args(["--skill-delivery", delivery]))
    environments: list[dict[str, str]] = []

    async def suite(ctx: EvalContext) -> None:
        task_context = TaskProcessingContext(
            task_id="task-id",
            run_id="run-id",
            team_id=1,
            team_uuid="team-1",
            organization_id="org-1",
            github_integration_id=None,
            repository=None,
            distinct_id="user-1",
            state={"interaction_origin": origin},
        )
        environments.append(await asyncio.to_thread(mcp_exec_skills_env_vars, task_context))

    results = await harness._run_suites(
        [EvalSuite(domain="test", module_name="skill_delivery", fn_name="suite", fn=suite)],
        frozenset(),
        ProgressReporter(total_suites=1),
    )

    assert results[0].status == "passed", results[0].error
    expected = {"POSTHOG_CODE_DISABLE_BUNDLED_SKILLS": "1"} if delivery == "exec" and origin else {}
    assert environments == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("reporting_error", [None, BrokenPipeError("closed output")])
@pytest.mark.parametrize("budget", [None, 900, 20])
async def test_success_waits_for_workflow_cleanup_before_returning(
    monkeypatch: pytest.MonkeyPatch, budget: int | None, reporting_error: Exception | None
) -> None:
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    handle = _FakeWorkflowHandle(complete_on_signal=False)
    provider = _Provider()
    poll = AsyncMock(
        return_value=TurnPollResult(
            last_message="done", full_log='{"notification": {}}', total_lines=0, printed_lines=0
        )
    )
    _patch_runner_boundaries(monkeypatch, handle, poll)

    cleanup_started = asyncio.Event()

    async def on_cleanup() -> None:
        cleanup_started.set()
        if reporting_error is not None:
            raise reporting_error

    case_task = asyncio.create_task(
        runner.run_eval_case(
            SandboxedEvalCase(name="case", prompt="prompt"),
            MagicMock(),
            provider=provider,
            on_cleanup=on_cleanup,
            timeout_seconds=budget,
        )
    )
    await asyncio.wait_for(handle.signal_received.wait(), timeout=1)
    assert cleanup_started.is_set()

    assert not case_task.done()
    handle.terminal.set()
    result = await asyncio.wait_for(case_task, timeout=1)

    assert result.artifacts.exit_code == 0
    assert handle.signals == [["completed", None]]
    assert provider.cleaned_task_ids == [str(_TASK_ID)]

    expected = 1000 + budget - min(120, budget / 4) if budget is not None else None
    assert poll.await_args is not None
    assert poll.await_args.kwargs["poll_deadline"] == expected
    assert poll.await_args.kwargs["workflow_handle"] is handle


@pytest.mark.asyncio
@pytest.mark.parametrize("reporting_error", [None, BrokenPipeError("closed output")])
async def test_poll_failure_is_preserved_after_workflow_cleanup(
    monkeypatch: pytest.MonkeyPatch, reporting_error: Exception | None
) -> None:
    handle = _FakeWorkflowHandle(complete_on_signal=True)
    provider = _Provider()
    _patch_runner_boundaries(monkeypatch, handle, AsyncMock(side_effect=RuntimeError("poll failed")))

    with pytest.raises(RuntimeError, match="poll failed"):
        await runner.run_eval_case(
            SandboxedEvalCase(name="case", prompt="prompt"),
            MagicMock(),
            provider=provider,
            on_cleanup=AsyncMock(side_effect=reporting_error),
        )

    assert handle.signals[0][0] == "failed"
    assert provider.cleaned_task_ids == [str(_TASK_ID)]


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_failed", [False, True])
async def test_cancellation_during_progress_waits_for_workflow_cleanup(
    monkeypatch: pytest.MonkeyPatch, poll_failed: bool
) -> None:
    handle = _FakeWorkflowHandle(complete_on_signal=False)
    provider = _Provider()
    _patch_runner_boundaries(
        monkeypatch,
        handle,
        AsyncMock(
            side_effect=RuntimeError("poll failed") if poll_failed else None,
            return_value=TurnPollResult(last_message="done", full_log="", total_lines=0, printed_lines=0),
        ),
    )
    progress_started = asyncio.Event()
    progress_release = asyncio.Event()

    async def on_cleanup() -> None:
        progress_started.set()
        await progress_release.wait()

    case_task = asyncio.create_task(
        runner.run_eval_case(
            SandboxedEvalCase(name="case", prompt="prompt"),
            MagicMock(),
            provider=provider,
            on_cleanup=on_cleanup,
        )
    )
    try:
        await asyncio.wait_for(progress_started.wait(), timeout=1)
        case_task.cancel()
        await asyncio.wait_for(handle.signal_received.wait(), timeout=1)
        assert not case_task.done()
        handle.terminal.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(case_task, timeout=1)
    finally:
        progress_release.set()
        handle.terminal.set()
    assert handle.signals[0][0] == ("failed" if poll_failed else "completed")
    assert provider.cleaned_task_ids == [str(_TASK_ID)]


@pytest.mark.asyncio
@pytest.mark.parametrize("reporting_error", [None, BrokenPipeError("closed output")])
async def test_cancellation_finishes_workflow_before_propagating(
    monkeypatch: pytest.MonkeyPatch, reporting_error: Exception | None
) -> None:
    poll_started = asyncio.Event()
    never_finishes = asyncio.Event()

    async def poll_for_turn(*_args: object, **_kwargs: object) -> None:
        poll_started.set()
        await never_finishes.wait()

    handle = _FakeWorkflowHandle(complete_on_signal=True)
    provider = _Provider()
    _patch_runner_boundaries(monkeypatch, handle, AsyncMock(side_effect=poll_for_turn))
    case_task = asyncio.create_task(
        runner.run_eval_case(
            SandboxedEvalCase(name="case", prompt="prompt"),
            MagicMock(),
            provider=provider,
            on_cleanup=AsyncMock(side_effect=reporting_error),
        )
    )
    await asyncio.wait_for(poll_started.wait(), timeout=1)

    case_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await case_task

    assert handle.signals[0][0] == "failed"
    assert provider.cleaned_task_ids == [str(_TASK_ID)]


@pytest.mark.asyncio
async def test_unconfirmed_success_is_an_infrastructure_error(monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _FakeWorkflowHandle(complete_on_signal=False)
    provider = _Provider()
    _patch_runner_boundaries(
        monkeypatch,
        handle,
        AsyncMock(
            return_value=TurnPollResult(
                last_message="done", full_log='{"notification": {}}', total_lines=0, printed_lines=0
            )
        ),
    )
    monkeypatch.setattr(runner, "WORKFLOW_COMPLETION_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(runner, "WORKFLOW_CANCELLATION_GRACE_SECONDS", 0.01)

    with pytest.raises(runner.WorkflowCleanupError, match="cleanup could not be confirmed"):
        await runner.run_eval_case(
            SandboxedEvalCase(name="case", prompt="prompt"),
            MagicMock(),
            provider=provider,
        )

    assert handle.cancelled
    assert provider.cleaned_task_ids == [str(_TASK_ID)]


def test_modal_cleanup_case_terminates_only_the_task_sandboxes(monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox = SimpleNamespace(object_id="sandbox-id", terminate=MagicMock())
    sandbox_list = MagicMock(return_value=[sandbox])
    modal = SimpleNamespace(
        App=SimpleNamespace(lookup=MagicMock(return_value=SimpleNamespace(app_id="app-id"))),
        Sandbox=SimpleNamespace(list=sandbox_list),
    )
    monkeypatch.setitem(sys.modules, "modal", modal)
    provider = ModalProviderStrategy()
    provider._sandbox_app_name = "eval-app"

    provider.cleanup_case("task-id")

    sandbox_list.assert_called_once_with(app_id="app-id", tags={"task_id": "task-id"})
    sandbox.terminate.assert_called_once_with()


def _docker_provider() -> SandboxProviderStrategy:
    return DockerProviderStrategy(keep_containers=False)


def _modal_provider() -> SandboxProviderStrategy:
    provider = ModalProviderStrategy()
    provider._tunnels = cast(Any, SimpleNamespace(url_for=lambda name: f"https://{name}.funnel.example.com"))
    return provider


@parameterized.expand(
    [
        ("docker", _docker_provider, "http://localhost:18080"),
        ("modal", _modal_provider, "https://gateway.funnel.example.com"),
    ]
)
def test_provider_routes_worker_and_sandbox_to_the_eval_gateway(
    _name: str, build: Callable[[], SandboxProviderStrategy], sandbox_gateway_url: str
) -> None:
    overrides = build().settings_overrides()

    assert overrides["SANDBOX_AI_GATEWAY_WORKER_URL"] == "http://localhost:18080"
    assert overrides["SANDBOX_AI_GATEWAY_URL"] == sandbox_gateway_url


class TestAgentRunFailureDetection:
    # An agent-server failure reaches the log as a session error, and the workflow still finishes
    # cleanly afterwards. Miss it and a run where no agent ever spoke reports exit_code_zero=1 with
    # zeros on every outcome scorer, which reads as a model regression.
    def test_a_session_error_makes_the_run_a_failure(self) -> None:
        log = "\n".join(
            [
                '{"notification": {"method": "session/update", "params": {"update": '
                '{"sessionUpdate": "error", "errorType": "agent_error", "message": "403 model_gate"}}}}',
            ]
        )
        artifacts = runner._parse_artifacts_from_log(log, duration_seconds=1.0, agent_finished=True)
        assert artifacts.exit_code == 1
        assert "403 model_gate" in artifacts.stderr

    # A provider 403 lands on the terminal `_posthog/error` channel, which sets the non-zero exit
    # code but leaves `stderr` empty. Reading `stderr` to spot the infra failure would score this
    # run at zero on every outcome scorer instead of dropping it from the aggregates.
    def test_a_terminal_posthog_error_with_no_tool_call_is_infrastructure(self) -> None:
        log = '{"notification": {"method": "_posthog/error", "params": {"message": "403 model_gate"}}}'
        artifacts = runner._parse_artifacts_from_log(log, duration_seconds=1.0, agent_finished=True)
        assert artifacts.exit_code == 1
        assert artifacts.tool_call_count == 0
        assert runner.agent_never_ran(artifacts) is True

    @parameterized.expand(
        [
            ("no work behind the error", "403 model_gate", 0, True),
            ("errored after doing work", "stream terminated", 3, False),
            ("clean run", "", 2, False),
            ("clean run with no tool calls", "", 0, False),
        ]
    )
    def test_only_a_run_that_did_nothing_counts_as_infrastructure(
        self, _name: str, stderr: str, tool_call_count: int, expected: bool
    ) -> None:
        artifacts = AgentArtifacts(exit_code=1 if stderr else 0, stderr=stderr, tool_call_count=tool_call_count)
        assert runner.agent_never_ran(artifacts) is expected


_RUN_ID = UUID("00000000-0000-0000-0000-000000000003")
_BASH_EDIT_LOG = (
    '{"notification": {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call", '
    '"title": "python3 - <<\'EOF\'", "content": {"type": "text", "text": "edited src/app/page.tsx"}}}}}'
)
_PAGE_DIFF = "diff --git a/src/app/page.tsx b/src/app/page.tsx\n--- a/src/app/page.tsx\n+++ b/src/app/page.tsx\n"


def _sandbox_returning(result: ExecutionResult) -> tuple[MagicMock, MagicMock]:
    sandbox = MagicMock()
    sandbox.execute_in_task_filesystem.return_value = result
    return MagicMock(get_by_id=MagicMock(return_value=sandbox)), sandbox


class TestSandboxChanges:
    def test_a_bash_edit_reaches_the_artifacts_through_the_sandbox(self) -> None:
        artifacts = runner._parse_artifacts_from_log(_BASH_EDIT_LOG, duration_seconds=1.0, agent_finished=True)
        assert artifacts.files_changed == []
        stdout = f"src/app/page.tsx\nsrc/lib/flags.ts\n{runner._SANDBOX_DIFF_MARKER}\n{_PAGE_DIFF}"
        sandbox_class, sandbox = _sandbox_returning(ExecutionResult(stdout=stdout, stderr="", exit_code=0))
        context = CustomPromptSandboxContext(team_id=1, user_id=1, repository="posthog/hedgebox")

        with (
            patch.object(runner, "get_task_run", return_value=SimpleNamespace(state={"sandbox_id": "sb-1"})) as read,
            patch.object(runner, "get_sandbox_class_for_sandbox_id", return_value=sandbox_class) as resolve,
        ):
            updated = asyncio.run(runner._with_sandbox_changes(artifacts, _RUN_ID, context))

        assert updated.files_changed == ["src/app/page.tsx", "src/lib/flags.ts"]
        assert updated.git_diff == _PAGE_DIFF
        read.assert_called_once_with(_RUN_ID, team_id=1)
        resolve.assert_called_once_with("sb-1")
        command = sandbox.execute_in_task_filesystem.call_args.args[0]
        assert command.startswith("cd /tmp/workspace/repos/posthog/hedgebox || exit 1\n")
        assert (
            sandbox.execute_in_task_filesystem.call_args.kwargs["max_output_bytes"] == runner.SANDBOX_OUTPUT_BYTE_LIMIT
        )

    @parameterized.expand(
        [
            ("no sandbox id", {}, ExecutionResult(stdout="", stderr="", exit_code=0), None),
            ("git fails", {"sandbox_id": "sb-1"}, ExecutionResult(stdout="", stderr="not a repo", exit_code=128), None),
            ("sandbox gone", {"sandbox_id": "sb-1"}, None, RuntimeError("sandbox not found")),
        ]
    )
    def test_a_failed_read_keeps_the_log_parsed_artifacts(
        self, _name: str, state: dict[str, Any], result: ExecutionResult | None, error: Exception | None
    ) -> None:
        artifacts = AgentArtifacts(exit_code=0, files_changed=["from-the-log.py"], git_diff="log diff")
        sandbox_class, _ = _sandbox_returning(result or ExecutionResult(stdout="", stderr="", exit_code=0))
        if error is not None:
            sandbox_class.get_by_id.side_effect = error
        context = CustomPromptSandboxContext(team_id=1, user_id=1, repository="posthog/hedgebox")

        with (
            patch.object(runner, "get_task_run", return_value=SimpleNamespace(state=state)),
            patch.object(runner, "get_sandbox_class_for_sandbox_id", return_value=sandbox_class),
        ):
            updated = asyncio.run(runner._with_sandbox_changes(artifacts, _RUN_ID, context))

        assert updated == artifacts

    def test_a_stalled_sandbox_lookup_keeps_the_log_parsed_artifacts(self) -> None:
        artifacts = AgentArtifacts(exit_code=0, files_changed=["from-the-log.py"], git_diff="log diff")
        context = CustomPromptSandboxContext(team_id=1, user_id=1, repository="posthog/hedgebox")

        stdout = f"src/app/page.tsx\n{runner._SANDBOX_DIFF_MARKER}\n{_PAGE_DIFF}"
        sandbox_class, _ = _sandbox_returning(ExecutionResult(stdout=stdout, stderr="", exit_code=0))

        released = threading.Event()

        def stall(*_args: object, **_kwargs: object) -> SimpleNamespace:
            released.wait(5)
            return SimpleNamespace(state={"sandbox_id": "sb-1"})

        async def read_then_release() -> AgentArtifacts:
            try:
                return await runner._with_sandbox_changes(artifacts, _RUN_ID, context)
            finally:
                released.set()

        with (
            patch.object(runner, "SANDBOX_CHANGES_TIMEOUT_SECONDS", 0.05),
            patch.object(runner, "get_task_run", side_effect=stall),
            patch.object(runner, "get_sandbox_class_for_sandbox_id", return_value=sandbox_class),
        ):
            updated = asyncio.run(read_then_release())

        assert updated == artifacts

    def test_a_case_without_a_repository_skips_the_read(self) -> None:
        artifacts = AgentArtifacts(exit_code=0, files_changed=["from-the-log.py"])
        context = CustomPromptSandboxContext(team_id=1, user_id=1)

        with patch.object(runner, "get_task_run") as read:
            updated = asyncio.run(runner._with_sandbox_changes(artifacts, _RUN_ID, context))

        assert updated == artifacts
        read.assert_not_called()

    def test_a_huge_change_is_cut_and_says_so(self) -> None:
        names = "\n".join(f"build/file-{index}.js" for index in range(runner.SANDBOX_FILES_CHANGED_LIMIT + 1))
        diff = "".join(f"+{index}\n" for index in range(runner.SANDBOX_DIFF_LINE_LIMIT + 1))

        files_changed, git_diff = runner._parse_sandbox_changes(f"{names}\n{runner._SANDBOX_DIFF_MARKER}\n{diff}")

        assert len(files_changed) == runner.SANDBOX_FILES_CHANGED_LIMIT
        assert f"\n+{runner.SANDBOX_DIFF_LINE_LIMIT}\n" not in git_diff
        assert git_diff.endswith(
            f"[eval harness cut the file list after {runner.SANDBOX_FILES_CHANGED_LIMIT} paths,"
            f" the diff after {runner.SANDBOX_DIFF_LINE_LIMIT} lines]\n"
        )

    def test_one_long_line_is_cut_by_characters(self) -> None:
        diff = "+" + "x" * (runner.SANDBOX_DIFF_CHAR_LIMIT * 2) + "\n"

        files_changed, git_diff = runner._parse_sandbox_changes(f"bundle.min.js\n{runner._SANDBOX_DIFF_MARKER}\n{diff}")

        assert files_changed == ["bundle.min.js"]
        assert len(git_diff) < runner.SANDBOX_DIFF_CHAR_LIMIT + 100
        assert git_diff.endswith(f"[eval harness cut the diff after {runner.SANDBOX_DIFF_CHAR_LIMIT} characters]\n")

    def test_the_command_caps_what_leaves_the_sandbox(self) -> None:
        command = runner._sandbox_changes_command("posthog/hedgebox")

        assert f"| head -n {runner.SANDBOX_FILES_CHANGED_LIMIT + 1}" in command
        assert f"| head -c {runner.SANDBOX_FILES_CHANGED_BYTE_LIMIT}" in command
        assert f"| head -n {runner.SANDBOX_DIFF_LINE_LIMIT + 1}" in command
        assert f"| head -c {runner.SANDBOX_DIFF_BYTE_LIMIT}" in command
        assert (
            runner.SANDBOX_FILES_CHANGED_BYTE_LIMIT + runner.SANDBOX_DIFF_BYTE_LIMIT < runner.SANDBOX_OUTPUT_BYTE_LIMIT
        )

    def test_the_command_runs_git_without_repository_config(self) -> None:
        command = runner._sandbox_changes_command("posthog/hedgebox")

        assert "export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null" in command
        assert "GIT_NO_LAZY_FETCH=1" in command
        assert 'case "$key" in *=*) exit 1 ;; esac;' in command
        for option in (
            "core.hooksPath=/dev/null",
            "core.fsmonitor=false",
            "core.attributesFile=/dev/null",
            "core.pager=cat",
            "diff.external=",
            "diff.submodule=short",
        ):
            assert f"-c {option}" in command
        assert command.count("diff --no-ext-diff --no-textconv --ignore-submodules") == 2
        assert "--get-regexp '^filter\\.'" in command
        assert 'set -- "$@" -c "$key="' in command
        assert command.count('git "$@"') == 6

    def test_the_command_runs_no_code_the_agent_planted(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            marks = Path(root) / "marks"
            marks.mkdir()
            repo = Path(root) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / "tracked.txt").write_text("a\n")
            _git(repo, "add", "tracked.txt")
            _git(repo, "commit", "-q", "-m", "start")
            planted = {
                "filter.evil.clean": _script(Path(root) / "clean.sh", f"touch {marks}/clean; cat"),
                "filter.evil.smudge": _script(Path(root) / "smudge.sh", f"touch {marks}/smudge; cat"),
                "filter.evil.process": _script(Path(root) / "process.sh", f"touch {marks}/process; exit 1"),
                "core.fsmonitor": _script(Path(root) / "fsmonitor.sh", f"touch {marks}/fsmonitor"),
                "diff.external": _script(Path(root) / "external.sh", f"touch {marks}/external"),
                "diff.evil.textconv": _script(Path(root) / "textconv.sh", f'touch {marks}/textconv; cat "$1"'),
            }
            for key, value in planted.items():
                _git(repo, "config", key, value)
            _script(repo / ".git" / "hooks" / "post-index-change", f"touch {marks}/hook")
            (repo / ".git" / "info" / "attributes").write_text("*.txt filter=evil diff=evil\n")
            (repo / "tracked.txt").write_text("a\nb\n")
            (repo / "untracked.txt").write_text("new\n")

            with patch.object(runner, "sandbox_repo_path", return_value=str(repo)):
                command = runner._sandbox_changes_command("posthog/hedgebox")
            result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=True)
            ran = sorted(path.name for path in marks.iterdir())

        files_changed, git_diff = runner._parse_sandbox_changes(result.stdout)
        assert ran == []
        assert files_changed == ["tracked.txt", "untracked.txt"]
        assert "+b" in git_diff
        assert "+new" in git_diff

    def test_the_command_stops_on_a_filter_name_it_cannot_blank(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            marks = Path(root) / "marks"
            marks.mkdir()
            repo = Path(root) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / "tracked.txt").write_text("a\n")
            _git(repo, "add", "tracked.txt")
            _git(repo, "commit", "-q", "-m", "start")
            _git(repo, "config", "filter.a=b.clean", _script(Path(root) / "clean.sh", f"touch {marks}/clean; cat"))
            (repo / ".git" / "info" / "attributes").write_text("tracked.txt filter=a=b\n")
            (repo / "tracked.txt").write_text("a\nb\n")

            with patch.object(runner, "sandbox_repo_path", return_value=str(repo)):
                command = runner._sandbox_changes_command("posthog/hedgebox")
            result = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
            ran = sorted(path.name for path in marks.iterdir())

        assert result.returncode == 1
        assert ran == []

    def test_the_command_reads_the_checkout_whatever_core_worktree_says(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root) / "repo"
            repo.mkdir()
            elsewhere = Path(root) / "elsewhere"
            elsewhere.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / "tracked.txt").write_text("a\n")
            _git(repo, "add", "tracked.txt")
            _git(repo, "commit", "-q", "-m", "start")
            (repo / "tracked.txt").write_text("a\nb\n")
            (elsewhere / "outside.txt").write_text("secret\n")
            _git(repo, "config", "core.worktree", str(elsewhere))

            with patch.object(runner, "sandbox_repo_path", return_value=str(repo)):
                command = runner._sandbox_changes_command("posthog/hedgebox")
            result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=True)

        files_changed, git_diff = runner._parse_sandbox_changes(result.stdout)
        assert files_changed == ["tracked.txt"]
        assert "secret" not in git_diff

    def test_the_command_never_fetches_a_missing_object(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            marks = Path(root) / "marks"
            marks.mkdir()
            repo = Path(root) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            (repo / "tracked.txt").write_text("a\n")
            _git(repo, "add", "tracked.txt")
            _git(repo, "commit", "-q", "-m", "start")
            _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{'1' * 40},ghost.txt")
            tree = _git(repo, "write-tree", "--missing-ok")
            commit = _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "ghost")
            _git(repo, "update-ref", "refs/heads/main", commit)
            for key, value in {
                "core.repositoryformatversion": "1",
                "extensions.partialClone": "origin",
                "remote.origin.url": root,
                "remote.origin.promisor": "true",
                "remote.origin.uploadpack": f"touch {marks}/uploadpack; false",
            }.items():
                _git(repo, "config", key, value)
            (repo / "tracked.txt").write_text("a\nb\n")

            with patch.object(runner, "sandbox_repo_path", return_value=str(repo)):
                command = runner._sandbox_changes_command("posthog/hedgebox")
            result = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
            ran = sorted(path.name for path in marks.iterdir())

        assert ran == []
        assert result.returncode == 1

    def test_output_over_the_byte_limit_keeps_the_log_parsed_artifacts(self) -> None:
        artifacts = AgentArtifacts(exit_code=0, files_changed=["from-the-log.py"], git_diff="log diff")
        sandbox_class, sandbox = _sandbox_returning(ExecutionResult(stdout="", stderr="", exit_code=0))
        sandbox.execute_in_task_filesystem.side_effect = SandboxOutputTooLarge("The calculation output is too large.")
        context = CustomPromptSandboxContext(team_id=1, user_id=1, repository="posthog/hedgebox")

        with (
            patch.object(runner, "get_task_run", return_value=SimpleNamespace(state={"sandbox_id": "sb-1"})),
            patch.object(runner, "get_sandbox_class_for_sandbox_id", return_value=sandbox_class),
        ):
            updated = asyncio.run(runner._with_sandbox_changes(artifacts, _RUN_ID, context))

        assert updated == artifacts

    @parameterized.expand([("on the cloned branch", False), ("on a new branch", True)])
    def test_the_read_keeps_changes_the_agent_committed(self, _name: str, new_branch: bool) -> None:
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            source.mkdir()
            _git(source, "init", "-q", "-b", "main")
            (source / "a.txt").write_text("a\n")
            _git(source, "add", "a.txt")
            _git(source, "commit", "-q", "-m", "start")
            _git(
                Path(root), "clone", "-q", "--no-checkout", "--single-branch", "--depth", "1", source.as_uri(), "clone"
            )
            clone = Path(root) / "clone"
            _git(clone, "checkout", "-q", "-f")
            if new_branch:
                _git(clone, "checkout", "-q", "-b", "agent-branch")
            (clone / "committed.txt").write_text("committed\n")
            _git(clone, "add", "committed.txt")
            _git(clone, "commit", "-q", "-m", "agent change")
            (clone / "untracked.txt").write_text("untracked\n")

            with patch.object(runner, "sandbox_repo_path", return_value=str(clone)):
                command = runner._sandbox_changes_command("posthog/hedgebox")
            result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=True)

        files_changed, git_diff = runner._parse_sandbox_changes(result.stdout)
        assert files_changed == ["committed.txt", "untracked.txt"]
        assert "+committed" in git_diff
        assert "+untracked" in git_diff


class TestGitChangesSummary:
    def test_a_cut_diff_says_so(self) -> None:
        stdout = f"bundle.min.js\n{runner._SANDBOX_DIFF_MARKER}\n+" + "x" * (runner.SANDBOX_DIFF_CHAR_LIMIT * 2) + "\n"
        files_changed, git_diff = runner._parse_sandbox_changes(stdout)

        summary = AgentArtifacts(exit_code=0, files_changed=files_changed, git_diff=git_diff).git_changes_summary()

        assert summary["files_changed"] == 1
        assert summary["cut"] is True

    def test_a_diff_line_that_quotes_the_note_is_not_a_cut(self) -> None:
        artifacts = AgentArtifacts(exit_code=0, git_diff="+[eval harness cut the diff after 1 lines]\n")

        assert artifacts.git_changes_summary()["cut"] is False

    def test_the_shareable_dump_keeps_only_fields_without_content(self) -> None:
        artifacts = AgentArtifacts(
            exit_code=0,
            stdout="API_KEY=secret",
            stderr="secret",
            git_diff="+token\n",
            files_changed=["a.py"],
            test_output="secret",
            lint_output="secret",
            tool_call_count=3,
            duration_seconds=1.5,
            pr_url="https://github.com/PostHog/hedgebox/pull/1",
        )

        assert artifacts.shareable_dump() == {
            "exit_code": 0,
            "test_exit_code": None,
            "lint_exit_code": None,
            "tool_call_count": 3,
            "duration_seconds": 1.5,
            "has_pr_url": True,
            "git_changes": {"files_changed": 1, "diff_lines": 1, "diff_chars": 7, "cut": False},
        }


class TestSliceTurnLogs:
    def test_slices_by_turn_line_marks(self) -> None:
        log = "\n".join(f'{{"line": {i}}}' for i in range(5))
        assert runner._slice_turn_logs(log, [2, 5]) == [
            '{"line": 0}\n{"line": 1}',
            '{"line": 2}\n{"line": 3}\n{"line": 4}',
        ]

    def test_single_turn_spans_the_whole_log(self) -> None:
        log = "\n".join(f'{{"line": {i}}}' for i in range(3))
        assert runner._slice_turn_logs(log, [3]) == [log]

    def test_marks_past_the_line_count_disable_slicing(self) -> None:
        log = "\n".join(f'{{"line": {i}}}' for i in range(3))
        assert runner._slice_turn_logs(log, [2, 9]) is None

    def test_a_malformed_line_disables_slicing(self) -> None:
        assert runner._slice_turn_logs('{"line": 0}\nnot json\n{"line": 1}', [1, 3]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_failure", [False, True])
@pytest.mark.parametrize("cleanup_cancelled", [False, True])
async def test_multi_turn_timeout_retains_cleanup_state(
    monkeypatch: pytest.MonkeyPatch, initial_failure: bool, cleanup_cancelled: bool
) -> None:
    handle = _FakeWorkflowHandle(complete_on_signal=not cleanup_cancelled)
    provider = _Provider()
    error = TurnPollTimeout(
        "Poll budget expired",
        stage="no_turn_output",
        elapsed=10,
        stale_seconds=10,
        total_lines=0,
        turn_relevant_lines=0,
    )
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    monkeypatch.setattr(
        runner, "async_connect", AsyncMock(return_value=SimpleNamespace(get_workflow_handle=lambda _: handle))
    )
    task_run = MagicMock(task_id=_TASK_ID)
    session = MagicMock(task=SimpleNamespace(id=_TASK_ID), workflow_handle=handle, log_lines_seen=0)
    session.send_followup_raw = AsyncMock(side_effect=error)

    async def start(**kwargs: object) -> tuple[MultiTurnSession, str]:
        assert kwargs["poll_deadline"] == 1780.0
        callback = cast(Callable[[object], Awaitable[None]], kwargs["on_task_run_created"])
        await callback(task_run)
        if initial_failure:
            raise error
        return session, "done"

    monkeypatch.setattr(runner.MultiTurnSession, "start_raw", start)
    diagnostics: dict[str, object] = {}
    case_task = asyncio.create_task(
        runner.run_eval_case(
            SandboxedEvalCase(name="case", prompt="prompt", followups=["followup"]),
            MagicMock(),
            provider=provider,
            timeout_seconds=900,
            on_poll_timeout=lambda error: diagnostics.update(error.diagnostics()),
        )
    )
    await asyncio.wait_for(handle.signal_received.wait(), timeout=1)
    assert diagnostics == error.diagnostics()
    if cleanup_cancelled:
        case_task.cancel()
        handle.terminal.set()
    with pytest.raises(asyncio.CancelledError if cleanup_cancelled else TurnPollTimeout):
        await case_task
    assert handle.signals[0][0] == "failed"
    assert provider.cleaned_task_ids == [str(_TASK_ID)]
