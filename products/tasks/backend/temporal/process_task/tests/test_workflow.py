import os
import json
import uuid
import random
import asyncio
import logging
import dataclasses
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from unittest.mock import AsyncMock, Mock, call

from django.conf import settings

from asgiref.sync import sync_to_async
from parameterized import parameterized
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    RetryState,
    TimeoutError as ActivityTimeoutError,
    TimeoutType,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker
from temporalio.workflow import ChildWorkflowCancellationType, ParentClosePolicy

from products.tasks.backend.logic.services.sandbox import Sandbox, SandboxBase, SandboxConfig, SandboxTemplate
from products.tasks.backend.models import SandboxSnapshot, TaskRun
from products.tasks.backend.temporal.babysit_pr.snapshot import BabysitJournal
from products.tasks.backend.temporal.constants import (
    IN_FLIGHT_TURN_IDLE_TIMEOUT_SECONDS,
    INACTIVITY_TIMEOUT_USER_SECONDS,
    SANDBOX_TTL_SNAPSHOT_LEAD,
    WARM_IDLE_TIMEOUT,
)
from products.tasks.backend.temporal.process_task import (
    credential_refresh as credential_refresh_module,
    workflow as process_task_workflow_module,
)
from products.tasks.backend.temporal.process_task.activities import (
    STEER_DECLINED_OUTCOME,
    CleanupSandboxInput,
    CompleteRunStreamInput,
    CreateSandboxForRepositoryInput,
    CreateSandboxForRepositoryOutput,
    GetSandboxForRepositoryOutput,
    InvalidateResumeSnapshotInput,
    PrepareSandboxForRepositoryOutput,
    StartAgentServerInput,
    StartAgentServerOutput,
    TaskProcessingContext,
    checkout_branch_in_sandbox,
    cleanup_sandbox,
    clone_repository_in_sandbox,
    complete_run_stream,
    create_sandbox_for_repository,
    emit_progress_activity,
    forward_pending_user_message,
    get_task_processing_context,
    inject_fresh_tokens_on_resume,
    invalidate_resume_snapshot,
    launch_agent_server,
    mark_repo_ready,
    prepare_sandbox_for_repository,
    read_sandbox_logs,
    start_agent_server,
    track_workflow_event,
    update_task_run_status,
)
from products.tasks.backend.temporal.process_task.activities.agent_egress import (
    AgentEgressProbeInput,
    await_agent_egress_git,
    await_agent_egress_github_api,
    await_agent_egress_github_api_helper,
)
from products.tasks.backend.temporal.process_task.activities.create_resume_snapshot import CreateResumeSnapshotOutput
from products.tasks.backend.temporal.process_task.activities.emit_progress_activity import EmitProgressInput
from products.tasks.backend.temporal.process_task.activities.persist_agent_memory import PersistAgentMemoryOutput
from products.tasks.backend.temporal.process_task.activities.refresh_sandbox_credentials import (
    RefreshSandboxCredentialsInput,
    RefreshSandboxCredentialsOutput,
    refresh_sandbox_credentials,
)
from products.tasks.backend.temporal.process_task.activities.send_followup_to_sandbox import (
    TURN_IN_FLIGHT_OUTCOME,
    SendFollowupToSandboxInput,
)
from products.tasks.backend.temporal.process_task.activities.update_task_run_status import (
    SANDBOX_GONE_STATE_KEY,
    TIMED_OUT_WALL_CLOCK_STATE_KEY,
)
from products.tasks.backend.temporal.process_task.credential_refresh import (
    SANDBOX_GONE_ERROR_MESSAGE,
    CredentialRefreshExitReason,
)
from products.tasks.backend.temporal.process_task.workflow import (
    AGENT_LOST_ERROR_MESSAGE,
    PendingFollowup,
    ProcessTaskInput,
    ProcessTaskOutput,
    ProcessTaskWorkflow,
    ResumedSandboxState,
)


def _build_context(
    *,
    github_integration_id: int | None,
    repository: str | None = "posthog/posthog-js",
    state: dict | None = None,
    use_modal_resume_snapshots: bool = True,
    sandbox_event_ingest_enabled: bool = False,
    environment: str | None = None,
    use_modal_vm_sandbox: bool = False,
    custom_image_name: str | None = None,
    origin_product: str | None = None,
    create_pr: bool = True,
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
        origin_product=origin_product,
        environment=environment,
        create_pr=create_pr,
        state=state or {},
        _branch="feature-branch",
        use_modal_resume_snapshots=use_modal_resume_snapshots,
        sandbox_event_ingest_enabled=sandbox_event_ingest_enabled,
        use_modal_vm_sandbox=use_modal_vm_sandbox,
        custom_image_name=custom_image_name,
    )


def test_activity_error_properties_includes_failed_activity_context():
    error = ActivityError(
        "Activity task timed out",
        scheduled_event_id=10,
        started_event_id=11,
        identity="worker-1",
        activity_type="get_pr_context",
        activity_id="activity-1",
        retry_state=RetryState.TIMEOUT,
    )
    error.__cause__ = TimeoutError("start-to-close timeout")

    assert ProcessTaskWorkflow._activity_error_properties(error) == {
        "temporal_activity_id": "activity-1",
        "temporal_activity_type": "get_pr_context",
        "temporal_activity_identity": "worker-1",
        "temporal_activity_retry_state": "TIMEOUT",
        "temporal_activity_scheduled_event_id": 10,
        "temporal_activity_started_event_id": 11,
        "cause_error_type": "TimeoutError",
        "cause_error_message": "start-to-close timeout",
    }


def test_activity_error_properties_names_the_application_failure_class():
    error = ActivityError(
        "Activity task failed",
        scheduled_event_id=10,
        started_event_id=11,
        identity="worker-1",
        activity_type="create_sandbox_for_repository",
        activity_id="activity-1",
        retry_state=RetryState.NON_RETRYABLE_FAILURE,
    )
    error.__cause__ = ApplicationError("Failed to create sandbox", type="SandboxProvisionError")

    properties = ProcessTaskWorkflow._activity_error_properties(error)

    assert properties["cause_error_type"] == "SandboxProvisionError"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("MODAL_TOKEN_ID") or not os.environ.get("MODAL_TOKEN_SECRET"),
    reason="MODAL_TOKEN_ID and MODAL_TOKEN_SECRET environment variables not set",
)
@pytest.mark.usefixtures("sandbox_ai_gateway")
class TestProcessTaskWorkflow:
    """
    End-to-end workflow tests using real Modal sandboxes.

    The workflow now starts an agent-server and waits for a completion signal
    or timeout. Tests verify the workflow starts correctly and handles signals.
    """

    @pytest.fixture
    def sandbox_task_api(self, settings, test_task_run: TaskRun) -> Callable[[SandboxBase], None]:
        settings.SANDBOX_API_URL = "http://127.0.0.1:8765"
        test_task_run.state = {"prewarmed": True, "await_user_message": True}
        test_task_run.save(update_fields=["state"])
        task = test_task_run.task
        payload = json.dumps(
            {
                "task": {
                    "id": str(task.id),
                    "team_id": task.team_id,
                    "title": task.title,
                    "description": task.description,
                    "repository": task.repository,
                    "origin_product": task.origin_product,
                },
                "run": {
                    "id": str(test_task_run.id),
                    "task": str(task.id),
                    "state": test_task_run.state,
                    "status": "in_progress",
                },
            }
        ).encode()
        server = Path(__file__).with_name("workflow_api.py").read_bytes()

        def task_api_is_already_serving(sandbox: SandboxBase) -> bool:
            result = sandbox.execute(
                "curl --fail --silent --max-time 2 http://127.0.0.1:8765/health",
                timeout_seconds=30,
            )
            return result.exit_code == 0

        def prepare_api(sandbox: SandboxBase) -> None:
            # The remote agent cannot read this process's test database. Serve its
            # task context inside the sandbox, without sending a prompt to an LLM.
            if task_api_is_already_serving(sandbox):
                return
            for path, content in [("/tmp/workflow-api.json", payload), ("/tmp/workflow_api.py", server)]:
                result = sandbox.write_file(path, content)
                assert result.exit_code == 0, result.stderr
            result = sandbox.execute("nohup python3 /tmp/workflow_api.py >/tmp/workflow-api.log 2>&1 </dev/null &")
            assert result.exit_code == 0, result.stderr
            result = sandbox.execute(
                "curl --fail --silent --retry 10 --retry-connrefused --retry-delay 1 "
                "--max-time 2 http://127.0.0.1:8765/health",
                timeout_seconds=30,
            )
            assert result.exit_code == 0, result.stderr

        return prepare_api

    async def _run_workflow_with_signal(
        self,
        run_id: str,
        prepare_api: Callable[[SandboxBase], None],
        signal_status: str = "completed",
        signal_error: str | None = None,
        create_pr: bool = True,
        cancel_during_refresh: bool = False,
    ) -> ProcessTaskOutput:
        workflow_id = str(uuid.uuid4())
        workflow_input = ProcessTaskInput(run_id=str(run_id), create_pr=create_pr)
        ready = asyncio.Event()
        refresh_started = asyncio.Event()

        @activity.defn(name="refresh_sandbox_credentials")
        async def refresh_and_observe(input: RefreshSandboxCredentialsInput) -> RefreshSandboxCredentialsOutput:
            if cancel_during_refresh:
                refresh_started.set()
                await asyncio.Future()
            return await refresh_sandbox_credentials(input)

        @activity.defn(name="start_agent_server")
        async def start_and_observe(input: StartAgentServerInput) -> StartAgentServerOutput:
            sandbox = await sync_to_async(Sandbox.get_by_id)(input.sandbox_id)
            await sync_to_async(prepare_api)(sandbox)
            try:
                result = await start_agent_server(input)
            except Exception:
                diagnostic = await sync_to_async(sandbox.execute)("cat /tmp/workflow-api.log /tmp/agent-server.log")
                activity.logger.error("Fixture API diagnostics: %s %s", diagnostic.stdout, diagnostic.stderr)
                raise
            ready.set()
            return result

        async with (
            await WorkflowEnvironment.start_time_skipping() as env,
            Worker(
                env.client,
                task_queue=settings.TASKS_TASK_QUEUE,
                workflows=[ProcessTaskWorkflow],
                activities=[
                    forward_pending_user_message,
                    get_task_processing_context,
                    prepare_sandbox_for_repository,
                    create_sandbox_for_repository,
                    inject_fresh_tokens_on_resume,
                    clone_repository_in_sandbox,
                    checkout_branch_in_sandbox,
                    start_and_observe,
                    emit_progress_activity,
                    read_sandbox_logs,
                    cleanup_sandbox,
                    complete_run_stream,
                    track_workflow_event,
                    update_task_run_status,
                    refresh_and_observe,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
                activity_executor=ThreadPoolExecutor(max_workers=10),
            ),
        ):
            handle = await env.client.start_workflow(
                ProcessTaskWorkflow.run,
                workflow_input,
                id=workflow_id,
                task_queue=settings.TASKS_TASK_QUEUE,
                retry_policy=RetryPolicy(maximum_attempts=1),
                execution_timeout=timedelta(minutes=60),
            )

            result_task = asyncio.create_task(handle.result())
            ready_task = asyncio.create_task(ready.wait())
            try:
                done, _ = await asyncio.wait(
                    [ready_task, result_task], timeout=180, return_when=asyncio.FIRST_COMPLETED
                )
                if result_task in done:
                    raise AssertionError(f"Workflow finished before completion signal: {result_task.result()}")
                assert ready_task in done, "Agent did not become ready"
                if cancel_during_refresh:
                    await asyncio.wait_for(refresh_started.wait(), timeout=30)
                await handle.signal(ProcessTaskWorkflow.complete_task, args=[signal_status, signal_error])
                result = await asyncio.wait_for(asyncio.shield(result_task), timeout=60)
            finally:
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
                if not result_task.done():
                    await handle.cancel()
                    await asyncio.wait({result_task}, timeout=30)
                    result_task.cancel()
                    await asyncio.gather(result_task, return_exceptions=True)

        return result

    def _create_test_snapshot(self, github_integration):
        sandbox = None
        try:
            config = SandboxConfig(
                name=f"test-workflow-snapshot-{random.randint(1, 99999)}",
                template=SandboxTemplate.DEFAULT_BASE,
            )
            sandbox = Sandbox.create(config)

            clone_result = sandbox.clone_repository("posthog/posthog-js", github_token="")
            if clone_result.exit_code != 0:
                raise Exception(f"Failed to clone repository: {clone_result.stderr}")

            snapshot_id = sandbox.create_snapshot()

            snapshot = SandboxSnapshot.objects.create(
                integration=github_integration,
                repos=["posthog/posthog-js"],
                external_id=snapshot_id,
                status=SandboxSnapshot.Status.COMPLETE,
            )
            return snapshot
        finally:
            if sandbox:
                sandbox.destroy()

    @pytest.mark.parametrize(
        "signal_status,signal_error,cancel_during_refresh",
        [("completed", None, False), ("failed", "Test error", False), ("completed", None, True)],
    )
    async def test_workflow_starts_agent_handles_signal_and_cleans_up(
        self,
        test_task_run,
        github_integration,
        sandbox_task_api,
        assert_sandbox_shutdown,
        signal_status,
        signal_error,
        cancel_during_refresh,
        monkeypatch,
    ):
        if cancel_during_refresh:
            monkeypatch.setattr(credential_refresh_module, "CREDENTIAL_REFRESH_INITIAL_DELAY", timedelta(seconds=0))
        snapshot = await sync_to_async(self._create_test_snapshot)(github_integration)

        try:
            result = await self._run_workflow_with_signal(
                test_task_run.id,
                sandbox_task_api,
                signal_status,
                signal_error,
                cancel_during_refresh=cancel_during_refresh,
            )

            assert result.success is True
            assert result.sandbox_id is not None

            await test_task_run.arefresh_from_db()
            assert test_task_run.status == signal_status
            assert test_task_run.error_message == signal_error

            await sync_to_async(assert_sandbox_shutdown)(result.sandbox_id, timeout_seconds=10)

        finally:
            await sync_to_async(snapshot.delete)()

    async def test_workflow_handles_missing_task(self):
        fake_task_id = str(uuid.uuid4())

        workflow_id = str(uuid.uuid4())
        workflow_input = ProcessTaskInput(run_id=fake_task_id)

        async with (
            await WorkflowEnvironment.start_time_skipping() as env,
            Worker(
                env.client,
                task_queue=settings.TASKS_TASK_QUEUE,
                workflows=[ProcessTaskWorkflow],
                activities=[
                    forward_pending_user_message,
                    get_task_processing_context,
                    prepare_sandbox_for_repository,
                    create_sandbox_for_repository,
                    inject_fresh_tokens_on_resume,
                    clone_repository_in_sandbox,
                    checkout_branch_in_sandbox,
                    start_agent_server,
                    read_sandbox_logs,
                    cleanup_sandbox,
                    complete_run_stream,
                    track_workflow_event,
                    update_task_run_status,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
                activity_executor=ThreadPoolExecutor(max_workers=10),
            ),
        ):
            # The run row does not exist, so the terminal status write raises
            # TaskRunDeletedError and the workflow fails rather than returning a result. A
            # workflow with no row left to update has nowhere to record an outcome, so
            # failing is the only way its end is visible.
            with pytest.raises(WorkflowFailureError) as failure:
                await env.client.execute_workflow(
                    ProcessTaskWorkflow.run,
                    workflow_input,
                    id=workflow_id,
                    task_queue=settings.TASKS_TASK_QUEUE,
                    retry_policy=RetryPolicy(maximum_attempts=1),
                    execution_timeout=timedelta(minutes=60),
                )

        # `WorkflowFailureError` carries only a generic message; the reason is in the cause
        # chain, so assert there rather than on `str(failure.value)`.
        causes = []
        error: BaseException | None = failure.value
        while error is not None:
            causes.append(str(error))
            error = error.__cause__
        assert any("no longer exists" in cause or "not found" in cause for cause in causes), causes


class TestSandboxDeadline:
    """The provider kills a sandbox on a fixed clock. An interactive run has to snapshot
    itself before that lands, because the teardown snapshot runs against a sandbox that is
    already gone."""

    def _workflow(
        self,
        *,
        deadline: datetime | None,
        mode: str = "interactive",
        use_modal_resume_snapshots: bool = True,
    ) -> ProcessTaskWorkflow:
        wf = ProcessTaskWorkflow()
        wf._context = _build_context(
            github_integration_id=123,
            state={"mode": mode},
            use_modal_resume_snapshots=use_modal_resume_snapshots,
        )
        wf._sandbox_ttl_expires_at = deadline
        return wf

    def test_deadline_from_a_pre_rollout_history_leaves_the_timer_unscheduled(self):
        wf = self._workflow(deadline=None)
        created = CreateSandboxForRepositoryOutput(sandbox_id="sb-1", sandbox_url="https://s", connect_token=None)

        wf._record_sandbox_deadline(created)

        assert wf._sandbox_ttl_expires_at is None
        assert wf._sandbox_deadline_snapshot_scheduled() is False

    def test_a_replacement_sandbox_starts_its_clock_over(self, monkeypatch):
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        wf = self._workflow(deadline=datetime(2026, 7, 16, 12, 0, tzinfo=UTC))
        wf._sandbox_ttl_snapshot_taken = True

        wf._record_sandbox_deadline(
            CreateSandboxForRepositoryOutput(
                sandbox_id="sb-2",
                sandbox_url="https://s",
                connect_token=None,
                ttl_expires_at="2026-07-16T18:00:00+00:00",
            )
        )

        assert wf._sandbox_ttl_expires_at == datetime(2026, 7, 16, 18, 0, tzinfo=UTC)
        assert wf._sandbox_ttl_snapshot_taken is False
        assert wf._sandbox_deadline_snapshot_scheduled() is True

    @parameterized.expand(
        [
            ("already_snapshotted", {"snapshot_taken": True}, False),
            ("non_interactive", {"mode": "one_off"}, False),
            ("resume_snapshots_disabled", {"use_modal_resume_snapshots": False}, False),
            ("interactive_with_snapshots", {}, True),
        ]
    )
    def test_only_runs_with_something_to_restore_wait_on_the_deadline(self, _name, overrides, expected):
        wf = self._workflow(
            deadline=datetime(2026, 7, 16, 12, 0, tzinfo=UTC),
            mode=overrides.get("mode", "interactive"),
            use_modal_resume_snapshots=overrides.get("use_modal_resume_snapshots", True),
        )
        wf._sandbox_ttl_snapshot_taken = overrides.get("snapshot_taken", False)

        assert wf._sandbox_deadline_snapshot_scheduled() is expected

    async def test_timer_sleeps_until_the_lead_time_before_the_deadline(self, monkeypatch):
        wf = self._workflow(deadline=datetime(2026, 7, 16, 12, 0, tzinfo=UTC))
        sleep_mock = AsyncMock()
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "now", Mock(return_value=datetime(2026, 7, 16, 9, 0, tzinfo=UTC))
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "sleep", sleep_mock)

        event = await wf._wait_for_sandbox_deadline()

        assert event == process_task_workflow_module.TaskEvent.SANDBOX_TTL_APPROACHING
        expected = (timedelta(hours=3) - SANDBOX_TTL_SNAPSHOT_LEAD).total_seconds()
        sleep_mock.assert_awaited_once_with(expected)

    async def test_a_deadline_already_inside_the_lead_time_fires_without_sleeping(self, monkeypatch):
        wf = self._workflow(deadline=datetime(2026, 7, 16, 12, 0, tzinfo=UTC))
        sleep_mock = AsyncMock()
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "now", Mock(return_value=datetime(2026, 7, 16, 11, 55, tzinfo=UTC))
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "sleep", sleep_mock)

        event = await wf._wait_for_sandbox_deadline()

        assert event == process_task_workflow_module.TaskEvent.SANDBOX_TTL_APPROACHING
        sleep_mock.assert_not_awaited()

    @pytest.mark.parametrize(
        "session_saved, agent_active, message_queued, minutes_to_limit, expected_sleep_seconds",
        [
            pytest.param(True, False, False, 10, None, id="idle_with_a_saved_session_ends_now"),
            pytest.param(False, False, False, 10, 600, id="unsaved_session_keeps_its_sandbox"),
            pytest.param(True, True, False, 10, 600, id="working_agent_keeps_its_sandbox"),
            pytest.param(True, False, True, 10, 600, id="queued_message_keeps_its_sandbox"),
            pytest.param(False, True, False, -1, None, id="limit_already_passed"),
        ],
    )
    async def test_a_run_left_on_an_expiring_sandbox_ends_when_idle_or_at_the_limit(
        self, monkeypatch, session_saved, agent_active, message_queued, minutes_to_limit, expected_sleep_seconds
    ):
        now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
        wf = self._workflow(deadline=now + timedelta(minutes=minutes_to_limit))
        wf.context.sandbox_rotation_enabled = True
        wf._sandbox_ttl_snapshot_saved = session_saved
        await wf.agent_state_changed(agent_active)
        if message_queued:
            wf._pending_followups.append(PendingFollowup(message="next", artifact_ids=[]))
        sleep_mock = AsyncMock()
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=now))
        monkeypatch.setattr(process_task_workflow_module.workflow, "sleep", sleep_mock)

        event = await wf._wait_for_sandbox_limit()

        assert event == process_task_workflow_module.TaskEvent.SANDBOX_TTL_REACHED
        if expected_sleep_seconds is None:
            sleep_mock.assert_not_awaited()
        else:
            sleep_mock.assert_awaited_once_with(expected_sleep_seconds)


class TestSandboxRotation:
    """Rotation moves a run onto a replacement sandbox before the provider kills the one it has.
    Anything that goes wrong has to leave the run on its current sandbox, which still has the
    lead time left on its clock."""

    def _workflow(self, monkeypatch, *, rotation_enabled: bool = True) -> ProcessTaskWorkflow:
        wf = ProcessTaskWorkflow()
        wf._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        wf._context.sandbox_rotation_enabled = rotation_enabled
        wf._sandbox_url = "https://old.example"
        wf._sandbox_connect_token = "old-token"
        wf._sandbox_jwt_kid = "kid-old"
        wf._sandbox_id_for_cleanup = "sb-old"
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        return wf

    def _relay(self, name: str) -> "asyncio.Task[None]":
        return cast("asyncio.Task[None]", name)

    def _snapshot(self, external_id: str | None = "snap-1") -> CreateResumeSnapshotOutput:
        return CreateResumeSnapshotOutput(external_id=external_id, snapshot_mount_path="/mnt/work")

    def _replacement(self, used_snapshot: bool = True) -> GetSandboxForRepositoryOutput:
        return GetSandboxForRepositoryOutput(
            sandbox_id="sb-new",
            sandbox_url="https://new.example",
            connect_token="new-token",
            used_snapshot=used_snapshot,
            should_create_snapshot=not used_snapshot,
        )

    @parameterized.expand(
        [
            ("idle_with_flag_on", {"end_of_turn_received": True}, True),
            ("flag_off", {"rotation_enabled": False, "end_of_turn_received": True}, False),
            ("agent_mid_turn", {"agent_active": True, "end_of_turn_received": False}, False),
            ("turn_open_after_followup_reset", {"agent_active": None, "end_of_turn_received": False}, False),
            ("turn_closed", {"agent_active": False, "end_of_turn_received": True}, True),
            ("run_finishing", {"task_completed": True, "end_of_turn_received": True}, False),
            ("followup_in_flight", {"followup_running": True, "end_of_turn_received": True}, False),
            (
                "followup_finished",
                {"followup_running": False, "followup_present": True, "end_of_turn_received": True},
                True,
            ),
        ]
    )
    def test_only_an_idle_run_with_the_flag_on_may_rotate(self, _name, overrides, expected):
        wf = ProcessTaskWorkflow()
        wf._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        wf._context.sandbox_rotation_enabled = overrides.get("rotation_enabled", True)
        wf._sandbox_rotation_idle = True
        wf._agent_active = overrides.get("agent_active", False)
        wf._end_of_turn_received = overrides["end_of_turn_received"]
        wf._task_completed = overrides.get("task_completed", False)
        if overrides.get("followup_running") or overrides.get("followup_present"):
            followup = Mock()
            followup.done.return_value = not overrides.get("followup_running", False)
            wf._active_followup_task = followup

        assert (wf._sandbox_rotation_block_reason() is None) is expected

    async def test_background_heartbeats_block_rotation_without_reopening_the_user_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))

        await wf.agent_state_changed(False)
        assert wf._sandbox_rotation_block_reason() is None

        await wf.heartbeat(agent_active=True)

        assert wf._end_of_turn_received is True
        assert wf._agent_active is False
        assert wf._sandbox_rotation_block_reason() == "agent_activity"

        await wf.agent_state_changed(False)
        assert wf._sandbox_rotation_block_reason() is None

    @pytest.mark.parametrize("signal", ["heartbeat", "agent_state_changed"])
    @pytest.mark.parametrize("finishes_before_snapshot", [True, False])
    async def test_activity_during_snapshot_preserves_the_live_sandbox(
        self, monkeypatch: pytest.MonkeyPatch, signal: str, finishes_before_snapshot: bool
    ) -> None:
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        await wf.agent_state_changed(False)

        async def snapshot_activity(
            activity_fn: object, _input: object, **_kwargs: object
        ) -> CreateResumeSnapshotOutput:
            assert activity_fn is process_task_workflow_module.create_resume_snapshot
            await getattr(wf, signal)(True)
            if finishes_before_snapshot:
                await wf.agent_state_changed(False)
            return self._snapshot()

        execute_activity = AsyncMock(side_effect=snapshot_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute_activity)
        relay = self._relay("relay-old")
        refresh = self._relay("refresh-old")

        rotation = await wf._rotate_sandbox_before_deadline("sb-old", relay, refresh)

        assert rotation.sandbox_id is None
        assert rotation.reason == "activity_during_snapshot"
        assert rotation.snapshot_saved is False
        assert rotation.relay_task is relay
        assert rotation.credential_refresh_task is refresh
        assert wf._sandbox_id_for_cleanup == "sb-old"
        assert wf._sandbox_url == "https://old.example"
        execute_activity.assert_awaited_once()

    async def test_the_credential_refresh_loop_follows_the_run_to_the_new_sandbox(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        monkeypatch.setattr(wf, "_get_sandbox_for_repository", AsyncMock(return_value=self._replacement()))
        monkeypatch.setattr(wf, "_start_agent_server", AsyncMock())
        cancelled: list[object] = []
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock(side_effect=lambda task: cancelled.append(task)))
        monkeypatch.setattr(wf, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        spawn_refresh = Mock(return_value=self._relay("refresh-new"))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", spawn_refresh)
        refresh_old = self._relay("refresh-old")

        await wf._rotate_sandbox_before_deadline("sb-old", None, refresh_old)

        assert refresh_old in cancelled
        spawn_refresh.assert_called_once_with("sb-new")

    @pytest.mark.parametrize("maintain, patched", [(False, True), (True, True), (True, False)])
    async def test_successful_rotation_repoints_the_run_and_drops_the_old_sandbox(self, monkeypatch, maintain, patched):
        wf = self._workflow(monkeypatch)
        now = datetime(2030, 1, 1, tzinfo=UTC)
        old_deadline = now + timedelta(minutes=5)
        new_deadline = now + timedelta(hours=6)
        wf._sandbox_ttl_expires_at = old_deadline
        wf.context.agent_egress_enrollment_enabled = True
        wf.context.agent_egress_maintain_for_run = maintain
        wf.context.agent_egress_observation_config = "/run/egress/enrollment.json"
        observed: list[AgentEgressProbeInput] = []
        admitted = asyncio.Event()

        async def child_workflow(_workflow: object, input: AgentEgressProbeInput, **kwargs: object) -> dict[int, int]:
            assert cleanup.await_count == 1
            observed.append(input)
            admitted.set()
            return {}

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child_workflow)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", lambda: now)
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda name: patched)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="egress-test")
        )
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        resume_flags_at_provision = {}
        egress_at_provision: list[bool] = []

        async def provision_replacement():
            state = wf.context.state or {}
            resume_flags_at_provision["value"] = (state.get("same_run_resume"), state.get("same_run_resume_idle"))
            egress_at_provision.append(wf.context.agent_egress_observation_config is not None)
            wf._sandbox_ttl_expires_at = new_deadline
            return self._replacement()

        monkeypatch.setattr(wf, "_get_sandbox_for_repository", provision_replacement)
        monkeypatch.setattr(wf, "_start_agent_server", AsyncMock())
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        cleanup = AsyncMock()
        monkeypatch.setattr(wf, "_cleanup_sandbox", cleanup)
        relay_new = self._relay("relay-new")
        refresh_new = self._relay("refresh-new")
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=relay_new))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=refresh_new))

        rotation = await wf._rotate_sandbox_before_deadline(
            "sb-old", self._relay("relay-old"), self._relay("refresh-old")
        )

        assert rotation.sandbox_id == "sb-new"
        assert rotation.relay_task is relay_new
        assert rotation.credential_refresh_task is refresh_new
        assert (wf._sandbox_url, wf._sandbox_connect_token) == ("https://new.example", "new-token")
        assert wf._sandbox_id_for_cleanup == "sb-new"
        assert resume_flags_at_provision["value"] == (True, True)
        cleanup.assert_awaited_once_with("sb-old", complete_stream=False)
        assert egress_at_provision == [maintain and patched]
        if maintain and patched:
            await asyncio.wait_for(admitted.wait(), timeout=5)
            assert len(observed) == 1
            assert observed[0].sandbox_id == "sb-new"
            assert observed[0].sandbox_expires_at == new_deadline.timestamp()
            assert observed[0].enrollment is True
        else:
            assert wf._agent_egress_observation_task is None
            assert observed == []

    async def test_the_replacement_is_built_from_the_snapshot_just_taken(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        monkeypatch.setattr(wf, "_get_sandbox_for_repository", AsyncMock(return_value=self._replacement()))
        monkeypatch.setattr(wf, "_start_agent_server", AsyncMock())
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        monkeypatch.setattr(wf, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))

        await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        state = wf.context.state or {}
        assert state["snapshot_external_id"] == "snap-1"
        assert state["snapshot_kind"] == "directory"
        assert state["snapshot_mount_path"] == "/mnt/work"

    async def test_routing_that_could_not_be_restored_is_reported_not_swallowed(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))

        async def fail_after_creating() -> GetSandboxForRepositoryOutput:
            wf._sandbox_id_for_cleanup = "sb-half-built"
            raise RuntimeError("agent server never came up")

        monkeypatch.setattr(wf, "_get_sandbox_for_repository", fail_after_creating)
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        monkeypatch.setattr(wf, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))
        monkeypatch.setattr(wf, "_restore_sandbox_connection_state", AsyncMock(return_value=False))

        rotation = await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        assert rotation.sandbox_id is None
        assert rotation.routing_restored is False

    async def test_a_replacement_built_without_the_snapshot_does_not_replace_the_live_sandbox(self, monkeypatch):
        # Provisioning reports success for a sandbox it had to build fresh, which holds the
        # branch head rather than the run's working tree. Completing the rotation there would
        # destroy the only copy of the agent's uncommitted work.
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        monkeypatch.setattr(
            wf, "_get_sandbox_for_repository", AsyncMock(return_value=self._replacement(used_snapshot=False))
        )
        monkeypatch.setattr(wf, "_start_agent_server", AsyncMock())
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        cleanup = AsyncMock()
        monkeypatch.setattr(wf, "_cleanup_sandbox", cleanup)
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))
        restore = AsyncMock(return_value=True)
        monkeypatch.setattr(wf, "_restore_sandbox_connection_state", restore)
        wf._sandbox_id_for_cleanup = "sb-new"

        rotation = await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        assert rotation.sandbox_id is None
        assert (wf._sandbox_url, wf._sandbox_connect_token) == ("https://old.example", "old-token")
        assert wf._sandbox_id_for_cleanup == "sb-old"
        cleanup.assert_awaited_once_with("sb-new", complete_stream=False)
        restore.assert_awaited_once_with("sb-old", "https://old.example", "old-token", "kid-old")

    async def test_initial_provisioning_remembers_the_signing_key_of_the_sandbox_it_created(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        wf._sandbox_jwt_kid = None
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=False,
            image_source="base_image",
            image_source_label="published sandbox base image",
            sandbox_creation_timeout_seconds=30 * 60,
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sb-provisioned",
            sandbox_url="https://provisioned.example",
            connect_token="provisioned-token",
            used_snapshot=True,
            jwt_kid="kid-provisioned",
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", AsyncMock(return_value=prepared))
        monkeypatch.setattr(wf, "_run_sandbox_creation_activity", AsyncMock(return_value=created))
        monkeypatch.setattr(wf, "_record_sandbox_deadline", Mock())
        monkeypatch.setattr(wf, "_emit_progress", AsyncMock())

        output = await wf._get_sandbox_for_repository()

        assert output.jwt_kid == "kid-provisioned"
        assert wf._sandbox_jwt_kid == "kid-provisioned"

    @pytest.mark.parametrize("ready", [True, False])
    @pytest.mark.parametrize("api_ready", [True, False])
    @pytest.mark.parametrize("helper_ready", [True, False])
    async def test_git_and_api_grants_are_ready_before_clone(
        self, monkeypatch, ready: bool, api_ready: bool, helper_ready: bool
    ) -> None:
        wf = self._workflow(monkeypatch)
        wf._context = _build_context(github_integration_id=None, repository="example/private")
        wf._context.agent_egress_git_reads = True
        wf._git_egress_supported = True
        wf._context.agent_egress_enrollment_enabled = True
        wf._context.agent_egress_observation_config = "/run/egress/enrollment.json"
        wf._context.github_api_read_access_requested = True
        wf._context.agent_egress_github_api_reads = True
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="example/private",
            github_token="",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="base",
            sandbox_creation_timeout_seconds=180,
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sb-git", sandbox_url="https://sandbox.example.com", connect_token=None
        )
        observing = asyncio.Event()
        events: list[str] = []

        async def child_workflow(workflow_fn, input: AgentEgressProbeInput, **kwargs):
            assert input.sandbox_id == "sb-git"
            assert input.enrollment
            events.append("enroll")
            observing.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("revoke")

        async def execute(activity_fn, input, **kwargs):
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                events.append("create")
                return created
            if activity_fn is await_agent_egress_git:
                await observing.wait()
                if not ready:
                    raise ValueError("enrollment unavailable")
                events.append("ready")
                return None
            if activity_fn is await_agent_egress_github_api:
                assert events[-1] == "ready"
                if not api_ready:
                    raise ValueError("api grant unavailable")
                events.append("api-ready")
                return None
            if activity_fn is await_agent_egress_github_api_helper:
                assert events[-1] == "api-ready"
                if not helper_ready:
                    raise ValueError("api helper unavailable")
                events.append("helper-ready")
                return None
            assert activity_fn is clone_repository_in_sandbox
            assert events[-1] == "helper-ready"
            assert input.github_token == ""
            assert input.repository == "example/private"
            events.append("clone")
            return None

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child_workflow)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda name: True)
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="egress-test")
        )
        monkeypatch.setattr(wf, "_emit_progress", AsyncMock())
        if ready and api_ready and helper_ready:
            result = await wf._get_sandbox_for_repository()
            assert result.sandbox_id == "sb-git"
        elif ready:
            failure = "api helper unavailable" if api_ready and not helper_ready else "api grant unavailable"
            with pytest.raises(ValueError, match=failure):
                await wf._get_sandbox_for_repository()
        else:
            with pytest.raises(ValueError, match="enrollment unavailable"):
                await wf._get_sandbox_for_repository()
        await wf._stop_egress_observation()
        expected = ["create", "enroll", "ready"] if ready else ["create", "enroll"]
        if ready and api_ready:
            expected.append("api-ready")
            if helper_ready:
                expected.append("helper-ready")
        if ready and api_ready and helper_ready:
            expected.append("clone")
        expected.append("revoke")
        assert events == expected

    @pytest.mark.parametrize("patch_enabled", [True, False])
    @pytest.mark.parametrize("api_ready", [True, False])
    async def test_api_only_enrollment_waits_without_git_readiness(
        self, monkeypatch, patch_enabled: bool, api_ready: bool
    ) -> None:
        wf = self._workflow(monkeypatch)
        wf._context = _build_context(github_integration_id=123, repository="example/private")
        wf._context.agent_egress_enrollment_enabled = True
        wf._context.agent_egress_observation_config = "/run/egress/enrollment.json"
        wf._context.github_api_read_access_requested = True
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sb-api", sandbox_url="https://sandbox.example.com", connect_token=None
        )
        events: list[str] = []
        observing = asyncio.Event()

        async def child_workflow(workflow_fn, input: AgentEgressProbeInput, **kwargs):
            assert input.sandbox_id == "sb-api"
            assert input.enrollment
            events.append("enroll")
            observing.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("revoke")

        async def execute(activity_fn, input, **kwargs):
            if activity_fn is prepare_sandbox_for_repository:
                return PrepareSandboxForRepositoryOutput(
                    sandbox_name="sandbox-name",
                    repository="example/private",
                    github_token="",
                    branch=None,
                    environment_variables={},
                    snapshot_id=None,
                    snapshot_external_id=None,
                    used_snapshot=False,
                    should_create_snapshot=False,
                    shallow_clone=True,
                    image_source="base_image",
                    image_source_label="base",
                    sandbox_creation_timeout_seconds=180,
                )
            if activity_fn is create_sandbox_for_repository:
                events.append("create")
                return created
            if activity_fn is await_agent_egress_git:
                raise AssertionError("API-only enrollment must not wait for Git readiness")
            if activity_fn is await_agent_egress_github_api:
                assert patch_enabled
                await asyncio.wait_for(observing.wait(), timeout=1)
                if not api_ready:
                    raise ValueError("api grant unavailable")
                events.append("api-ready")
                return None
            assert activity_fn is clone_repository_in_sandbox
            assert events[-1] == ("api-ready" if patch_enabled else "create")
            events.append("clone")
            return None

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child_workflow)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda _marker: patch_enabled)
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="egress-test")
        )
        monkeypatch.setattr(wf, "_emit_progress", AsyncMock())
        if patch_enabled and not api_ready:
            with pytest.raises(ValueError, match="api grant unavailable"):
                await wf._get_sandbox_for_repository()
            expected = ["create", "enroll", "revoke"]
        else:
            result = await wf._get_sandbox_for_repository()
            assert result.sandbox_id == "sb-api"
            expected = ["create", "enroll", "api-ready", "clone", "revoke"] if patch_enabled else ["create", "clone"]
        await wf._stop_egress_observation()
        assert events == expected

    @pytest.mark.parametrize("sized, expected", [(True, True), (False, False)])
    async def test_preview_stays_enabled_only_when_the_sandbox_was_sized_for_it(self, monkeypatch, sized, expected):
        wf = self._workflow(monkeypatch)
        wf._sandbox_jwt_kid = None
        wf._dev_stack_preview_enabled = True
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=False,
            image_source="base_image",
            image_source_label="published sandbox base image",
            sandbox_creation_timeout_seconds=30 * 60,
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sb-provisioned",
            sandbox_url="https://provisioned.example",
            connect_token="provisioned-token",
            used_snapshot=True,
            dev_stack_preview_sized=sized,
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", AsyncMock(return_value=prepared))
        monkeypatch.setattr(wf, "_run_sandbox_creation_activity", AsyncMock(return_value=created))
        monkeypatch.setattr(wf, "_record_sandbox_deadline", Mock())
        monkeypatch.setattr(wf, "_emit_progress", AsyncMock())

        output = await wf._get_sandbox_for_repository()

        assert output.dev_stack_preview_sized is sized
        assert wf._dev_stack_preview_enabled is expected

    @pytest.mark.parametrize(
        "snapshot_invalidated, expected_saved",
        [(False, True), (True, False)],
    )
    async def test_an_abandoned_rotation_reports_the_snapshot_it_already_took(
        self, monkeypatch, snapshot_invalidated, expected_saved
    ):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))

        async def fail_after_creating() -> GetSandboxForRepositoryOutput:
            wf._sandbox_id_for_cleanup = "sb-half-built"
            wf._resume_snapshot_invalidated = snapshot_invalidated
            raise RuntimeError("agent server never came up")

        monkeypatch.setattr(wf, "_get_sandbox_for_repository", fail_after_creating)
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        monkeypatch.setattr(wf, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))
        monkeypatch.setattr(wf, "_restore_sandbox_connection_state", AsyncMock(return_value=True))

        rotation = await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        assert rotation.sandbox_id is None
        assert rotation.snapshot_saved is expected_saved

    @pytest.mark.parametrize("routing_restored, run_completed", [(True, False), (False, False), (True, True)])
    async def test_an_abandoned_rotation_puts_the_live_sandbox_back_on_the_clock_it_had(
        self, monkeypatch, routing_restored, run_completed
    ):
        wf = self._workflow(monkeypatch)
        old_deadline = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
        wf.context.agent_egress_enrollment_enabled = True
        wf.context.agent_egress_maintain_for_run = True
        wf.context.agent_egress_observation_config = "/run/egress/enrollment.json"
        wf._task_completed = run_completed
        requests: list[AgentEgressProbeInput] = []

        async def child_workflow(_workflow: object, input: AgentEgressProbeInput, **kwargs: object) -> dict[int, int]:
            requests.append(input)
            return {}

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child_workflow)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", lambda: old_deadline - timedelta(minutes=5))
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda name: True)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="egress-test")
        )
        wf._sandbox_ttl_expires_at = old_deadline
        wf._sandbox_ttl_snapshot_taken = True
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))

        async def provision_replacement_then_fail() -> GetSandboxForRepositoryOutput:
            wf._sandbox_id_for_cleanup = "sb-new"
            wf._sandbox_jwt_kid = "kid-new"
            wf._sandbox_ttl_expires_at = datetime(2026, 7, 16, 18, 0, tzinfo=UTC)
            wf._sandbox_ttl_snapshot_taken = False
            raise RuntimeError("agent server never came up")

        monkeypatch.setattr(wf, "_get_sandbox_for_repository", provision_replacement_then_fail)
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        monkeypatch.setattr(wf, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))
        restore = AsyncMock(return_value=routing_restored)
        monkeypatch.setattr(wf, "_restore_sandbox_connection_state", restore)

        await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        assert wf._sandbox_jwt_kid == "kid-old"
        assert wf._sandbox_ttl_expires_at == old_deadline
        assert wf._sandbox_ttl_snapshot_taken is True
        restore.assert_awaited_once_with("sb-old", "https://old.example", "old-token", "kid-old")
        if routing_restored and not run_completed:
            assert wf._agent_egress_observation_task is not None
            await wf._agent_egress_observation_task
            assert len(requests) == 1
            assert requests[0].sandbox_id == "sb-old"
            assert requests[0].sandbox_expires_at == old_deadline.timestamp()
        else:
            assert wf._agent_egress_observation_task is None
            assert requests == []

    async def test_a_snapshot_that_did_not_happen_leaves_the_run_where_it_is(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot(None)))
        provision = AsyncMock()
        monkeypatch.setattr(wf, "_get_sandbox_for_repository", provision)
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())

        relay_old = self._relay("relay-old")
        refresh_old = self._relay("refresh-old")
        rotation = await wf._rotate_sandbox_before_deadline("sb-old", relay_old, refresh_old)

        assert rotation.sandbox_id is None
        assert rotation.relay_task is relay_old
        assert rotation.credential_refresh_task is refresh_old
        provision.assert_not_awaited()

    @pytest.mark.parametrize("slow_step", ["in_flight_persist", "rotation_persist"])
    async def test_slow_memory_persistence_leaves_time_for_the_deadline_snapshot(self, monkeypatch, slow_step):
        wf = self._workflow(monkeypatch)
        wf._agent_memory_persist_enabled = True
        wf.context.task_created_by_id = 42
        clock = [datetime(2026, 11, 6, 12, 0, tzinfo=UTC)]
        expires_at = clock[0] + timedelta(minutes=10)
        wf._sandbox_ttl_expires_at = expires_at
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", lambda: clock[0])
        if slow_step == "in_flight_persist":

            async def never_finishes() -> None:
                await asyncio.Future[None]()

            wf._agent_memory_persist_task = asyncio.create_task(never_finishes())

        async def wait_until_timeout(condition, *, timeout):
            clock[0] += timeout
            raise TimeoutError

        async def persist_until_timeout(activity_fn, activity_input, **kwargs):
            clock[0] += kwargs["schedule_to_close_timeout"]
            raise TimeoutError("persist ran out of time")

        monkeypatch.setattr(process_task_workflow_module.workflow, "wait_condition", wait_until_timeout)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", persist_until_timeout)
        snapshot_started_at: list[datetime] = []

        async def record_snapshot(sandbox_id, *, reason, allow_pruning):
            snapshot_started_at.append(clock[0])
            return self._snapshot(None)

        monkeypatch.setattr(wf, "_create_resume_snapshot_output", record_snapshot)

        # An unbounded drain would wait forever on the in-flight persist.
        await asyncio.wait_for(
            wf._rotate_sandbox_before_deadline("sb-old", self._relay("relay-old"), self._relay("refresh-old")),
            timeout=5,
        )

        # The run loop takes the fallback snapshot as soon as the rotation returns.
        latest_snapshot_start = snapshot_started_at[0] if snapshot_started_at else clock[0]
        assert latest_snapshot_start <= expires_at - timedelta(minutes=5)
        if slow_step == "in_flight_persist":
            wf._agent_memory_persist_task.cancel()  # type: ignore[union-attr]

    @pytest.mark.parametrize(
        "persist_result, expected_reason",
        [
            (PersistAgentMemoryOutput(outcome="persisted"), "snapshot_missing"),
            (PersistAgentMemoryOutput(outcome="actor_changed"), "memory_persist_failed"),
            (PersistAgentMemoryOutput(outcome="unsupported"), "memory_persist_failed"),
            (PersistAgentMemoryOutput(outcome="partial"), "memory_persist_failed"),
            (
                PersistAgentMemoryOutput(outcome="sandbox_not_running", error="Sandbox not running"),
                "memory_persist_failed",
            ),
            (RuntimeError("retries exhausted"), "memory_persist_failed"),
        ],
    )
    async def test_rotation_proceeds_only_after_memory_is_saved(self, monkeypatch, persist_result, expected_reason):
        wf = self._workflow(monkeypatch)
        wf._agent_memory_persist_enabled = True
        wf.context.task_created_by_id = 42
        in_flight_finished = asyncio.Event()

        async def in_flight_persist() -> None:
            in_flight_finished.set()

        wf._agent_memory_persist_task = asyncio.ensure_future(in_flight_persist())

        async def run_persist_activity(activity_fn, activity_input, **kwargs):
            assert in_flight_finished.is_set()
            if isinstance(persist_result, Exception):
                raise persist_result
            return persist_result

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", run_persist_activity)
        # A missing snapshot stops the rotation right after a successful persist.
        snapshot = AsyncMock(return_value=self._snapshot(None))
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", snapshot)
        provision = AsyncMock()
        monkeypatch.setattr(wf, "_get_sandbox_for_repository", provision)

        relay_old = self._relay("relay-old")
        refresh_old = self._relay("refresh-old")
        rotation = await wf._rotate_sandbox_before_deadline("sb-old", relay_old, refresh_old)

        assert rotation.sandbox_id is None
        assert rotation.relay_task is relay_old
        assert rotation.credential_refresh_task is refresh_old
        assert rotation.reason == expected_reason
        assert snapshot.await_count == (1 if expected_reason == "snapshot_missing" else 0)
        provision.assert_not_awaited()

    async def test_the_replacements_own_agent_server_boot_keeps_the_rotation(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        monkeypatch.setattr(wf, "_get_sandbox_for_repository", AsyncMock(return_value=self._replacement()))

        async def boot_reports_activity(_output: GetSandboxForRepositoryOutput) -> None:
            await wf.heartbeat(True)

        monkeypatch.setattr(wf, "_start_agent_server", boot_reports_activity)
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        monkeypatch.setattr(wf, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))

        rotation = await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        assert rotation.sandbox_id == "sb-new"
        assert rotation.reason == "none"

    async def test_a_history_without_the_patch_still_aborts_after_the_boot(self, monkeypatch):
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(
            process_task_workflow_module, "_check_rotation_activity_before_boot", Mock(return_value=False)
        )
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        monkeypatch.setattr(wf, "_get_sandbox_for_repository", AsyncMock(return_value=self._replacement()))

        async def boot_reports_activity(_output: GetSandboxForRepositoryOutput) -> None:
            await wf.heartbeat(True)

        monkeypatch.setattr(wf, "_start_agent_server", boot_reports_activity)
        monkeypatch.setattr(wf, "_cancel_relay", AsyncMock())
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=None))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=None))

        rotation = await wf._rotate_sandbox_before_deadline("sb-old", None, None)

        assert rotation.sandbox_id is None
        assert rotation.reason == "activity_during_handoff"

    @pytest.mark.parametrize(
        "reason, phase, event_ingest",
        [
            ("provision_failed", "provision", False),
            ("activity_during_handoff", "provision", False),
            ("activity_during_handoff", "provision", True),
            ("provision_failed", "startup", False),
        ],
    )
    async def test_an_abandoned_replacement_restores_the_old_sandbox_and_its_relay(
        self, monkeypatch: pytest.MonkeyPatch, reason: str, phase: str, event_ingest: bool
    ) -> None:
        wf = self._workflow(monkeypatch)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(wf, "_create_resume_snapshot_output", AsyncMock(return_value=self._snapshot()))
        activity_started = asyncio.Event()
        activity_observed = asyncio.Event()
        relay_ready = asyncio.Event()

        async def report_activity() -> None:
            await wf.heartbeat(True)
            await wf.agent_state_changed(False)

        async def relay_activity() -> None:
            relay_ready.set()
            await activity_started.wait()
            await report_activity()
            activity_observed.set()
            await asyncio.Future[None]()

        async def refresh_credentials() -> None:
            await asyncio.Event().wait()

        relay_old = None if event_ingest else asyncio.create_task(relay_activity())
        refresh_old = asyncio.create_task(refresh_credentials())

        async def resume_activity() -> None:
            if event_ingest:
                await report_activity()
            else:
                assert relay_old is not None and not relay_old.done()
                activity_started.set()
                await asyncio.wait_for(activity_observed.wait(), timeout=1)

        async def provision() -> GetSandboxForRepositoryOutput:
            wf._sandbox_id_for_cleanup = "sb-half-built"
            wf._sandbox_jwt_kid = "kid-half-built"
            if reason == "provision_failed" and phase == "provision":
                raise RuntimeError("agent server never came up")
            if phase == "provision":
                await resume_activity()
            return self._replacement()

        async def start(_output: GetSandboxForRepositoryOutput) -> None:
            if relay_old is not None:
                assert not relay_old.done()
                await relay_ready.wait()
            if phase == "startup":
                await resume_activity()
                if reason == "provision_failed":
                    raise RuntimeError("agent server never came up")

        monkeypatch.setattr(wf, "_get_sandbox_for_repository", provision)
        monkeypatch.setattr(wf, "_start_agent_server", start)
        cleanup = AsyncMock()
        monkeypatch.setattr(wf, "_cleanup_sandbox", cleanup)
        relay_restarted = self._relay("relay-restarted")
        monkeypatch.setattr(wf, "_spawn_event_relay", Mock(return_value=relay_restarted))
        monkeypatch.setattr(wf, "_spawn_credential_refresh", Mock(return_value=self._relay("refresh-restarted")))
        restore = AsyncMock(return_value=True)
        monkeypatch.setattr(wf, "_restore_sandbox_connection_state", restore)

        try:
            rotation = await wf._rotate_sandbox_before_deadline("sb-old", relay_old, refresh_old)
        finally:
            for task in (relay_old, refresh_old):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (relay_old, refresh_old) if task is not None), return_exceptions=True
            )

        assert rotation.sandbox_id is None
        assert rotation.reason == reason
        assert rotation.snapshot_saved is (reason == "provision_failed" and phase == "provision")
        assert rotation.relay_task is relay_restarted
        assert rotation.routing_restored is True
        assert wf._sandbox_id_for_cleanup == "sb-old"
        assert (wf._sandbox_url, wf._sandbox_connect_token) == ("https://old.example", "old-token")
        assert wf._sandbox_jwt_kid == "kid-old"
        cleanup.assert_awaited_once_with("sb-half-built", complete_stream=False)
        restore.assert_awaited_once_with("sb-old", "https://old.example", "old-token", "kid-old")


class TestProcessTaskFollowupDispatch:
    async def test_declined_steers_requeue_in_arrival_order(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        release_initial = asyncio.Event()
        deliveries: list[tuple[str | None, bool]] = []

        async def fake_send_followup(
            *, message, artifact_ids, actor_user_id=None, message_id=None, context=None, steer=False
        ):
            deliveries.append((message, steer))
            if message == "keep working":
                await release_initial.wait()
            elif steer:
                return STEER_DECLINED_OUTCOME
            return None

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", fake_send_followup)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=Mock()))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_followup_message("keep working")
        assert await workflow._dispatch_next_followup() is True
        await asyncio.sleep(0)

        await workflow.send_steer_message("use green instead")
        assert await workflow._dispatch_next_followup() is True
        await workflow.send_steer_message("use blue instead")
        assert await workflow._dispatch_next_followup() is True

        assert deliveries == [
            ("keep working", False),
            ("use green instead", True),
            ("use blue instead", True),
        ]
        assert [(followup.message, followup.steer) for followup in workflow._pending_followups] == [
            ("use green instead", False),
            ("use blue instead", False),
        ]
        release_initial.set()
        await workflow._finish_active_followup()
        assert deliveries == [
            ("keep working", False),
            ("use green instead", True),
            ("use blue instead", True),
            ("use green instead", False),
            ("use blue instead", False),
        ]

    async def test_sender_message_id_survives_concurrent_dispatch(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        deliveries: list[tuple[str | None, str | None, bool]] = []

        async def fake_send_followup(
            *, message, artifact_ids, actor_user_id=None, message_id=None, context=None, steer=False
        ):
            deliveries.append((message, message_id, steer))
            return None

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", fake_send_followup)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=Mock()))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_followup_message("from Slack", [], "message-123")
        assert await workflow._dispatch_next_followup() is True
        await workflow._finish_active_followup()

        assert deliveries == [("from Slack", "message-123", False)]

    async def test_duplicate_sender_message_id_is_queued_once(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_followup_message("first", [], "message-123")
        await workflow.send_followup_message("duplicate", [], "message-123")

        assert [(item.message, item.message_id) for item in workflow._pending_followups] == [("first", "message-123")]

    async def test_sender_message_id_deduplication_is_bounded(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        for index in range(501):
            await workflow.send_followup_message(f"message {index}", [], f"message-{index}")
        await workflow.send_followup_message("duplicate", [], "message-1")

        assert len(workflow._accepted_message_ids) == 500
        assert len(workflow._pending_followups) == 501

    async def test_same_message_id_from_different_senders_is_not_deduplicated(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_followup_message("first", [], "message-1", actor_user_id=1)
        await workflow.send_followup_message("second", [], "message-1", actor_user_id=2)

        assert [item.message for item in workflow._pending_followups] == ["first", "second"]

    async def test_native_steer_preserves_sender_identity(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        deliveries: list[tuple[int | None, str | None, dict[str, object] | None, bool]] = []

        async def fake_send_followup(
            *, message, artifact_ids, actor_user_id=None, message_id=None, context=None, steer=False
        ):
            deliveries.append((actor_user_id, message_id, context, steer))
            return None

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", fake_send_followup)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=Mock()))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_steer_message(
            "from Slack",
            [],
            "message-123",
            42,
            {"actor_slack_user_id": "U1"},
        )
        assert await workflow._dispatch_next_followup() is True
        await workflow._finish_active_followup()

        assert deliveries == [(42, "message-123", {"actor_slack_user_id": "U1"}, True)]

    async def test_terminal_drain_closes_followup_admission(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow._finish_active_followup()
        await workflow.send_steer_message("too late")

        assert workflow._pending_followup is None
        assert workflow._pending_followups == []

    async def test_final_drain_rejects_followup_while_active_dispatch_finishes(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        release_initial = asyncio.Event()
        deliveries: list[str | None] = []

        async def fake_send_followup(
            *, message, artifact_ids, actor_user_id=None, message_id=None, context=None, steer=False
        ):
            deliveries.append(message)
            if message == "keep working":
                await release_initial.wait()
            return None

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", fake_send_followup)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=Mock()))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_followup_message("keep working")
        assert await workflow._dispatch_next_followup() is True
        await asyncio.sleep(0)

        finish_task = asyncio.create_task(workflow._finish_active_followup())
        await asyncio.sleep(0)
        assert workflow._shutting_down is True

        await workflow.send_followup_message("arrived during drain")
        release_initial.set()
        await finish_task

        assert deliveries == ["keep working"]
        assert workflow._pending_followups == []

    async def test_cancellation_stops_active_followup_and_discards_queue(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        followup_cancelled = asyncio.Event()

        async def fake_send_followup(
            *, message, artifact_ids, actor_user_id=None, message_id=None, context=None, steer=False
        ):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                followup_cancelled.set()
                raise

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", fake_send_followup)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=Mock()))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_followup_message("keep working")
        assert await workflow._dispatch_next_followup() is True
        await asyncio.sleep(0)
        await workflow.send_followup_message("queued work")

        await workflow.complete_task("cancelled", "Stopped by user")
        await workflow._finish_active_followup()

        assert followup_cancelled.is_set()
        assert workflow._active_followup_task is None
        assert workflow._pending_followup is None
        assert workflow._pending_followups == []

    async def test_completion_waits_for_declined_steer_fallback(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        release_steer = asyncio.Event()
        deliveries: list[tuple[str | None, bool]] = []

        async def fake_send_followup(
            *, message, artifact_ids, actor_user_id=None, message_id=None, context=None, steer=False
        ):
            deliveries.append((message, steer))
            if steer:
                await release_steer.wait()
                return STEER_DECLINED_OUTCOME
            return None

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", fake_send_followup)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=Mock()))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow.send_steer_message("finish in green")
        assert await workflow._dispatch_next_followup() is True
        await asyncio.sleep(0)

        await workflow.complete_task()
        release_steer.set()
        await workflow._finish_active_followup()

        assert deliveries == [("finish in green", True), ("finish in green", False)]
        assert workflow._pending_followup is None
        assert workflow._pending_followups == []


class TestFollowupDeliveryFailureBookkeeping:
    def _workflow(self, monkeypatch, *, mode: str, delivery_error: Exception | None = None):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, state={"mode": mode})
        emitted: list[EmitProgressInput] = []

        async def fake_execute_activity(_activity, activity_input, **_kwargs):
            if isinstance(activity_input, SendFollowupToSandboxInput):
                raise delivery_error or RuntimeError("delivery failed")
            if isinstance(activity_input, EmitProgressInput):
                emitted.append(activity_input)
            return None

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        return workflow, emitted

    async def test_failed_interactive_delivery_releases_the_message_for_retry(self, monkeypatch):
        workflow, emitted = self._workflow(monkeypatch, mode="interactive")

        await workflow.send_followup_message("try this", [], "msg-1")
        assert len(workflow._pending_followups) == 1

        result = await workflow._send_followup_to_sandbox("try this", [], message_id="msg-1")

        assert result is None
        assert workflow._task_completed is False
        assert workflow._completion_status == "completed"
        assert [(e.step, e.status) for e in emitted] == [("followup_delivery", "failed")]

        await workflow.send_followup_message("try this", [], "msg-1")
        assert len(workflow._pending_followups) == 2

    async def test_failed_background_delivery_terminalizes_the_run(self, monkeypatch):
        workflow, emitted = self._workflow(monkeypatch, mode="background")

        result = await workflow._send_followup_to_sandbox("try this", [], message_id="msg-1")

        assert result is None
        assert workflow._task_completed is True
        assert workflow._completion_status == "failed"
        assert workflow._completion_error_type == "followup_delivery_failed"
        assert emitted == []

    async def test_agent_failure_after_a_failed_delivery_names_no_activity(self, monkeypatch):
        delivery_error = ActivityError(
            "Activity task failed",
            scheduled_event_id=10,
            started_event_id=11,
            identity="worker-1",
            activity_type="send_followup_to_sandbox",
            activity_id="activity-1",
            retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
        )
        delivery_error.__cause__ = ApplicationError("Sandbox session is dead", type="RuntimeError")
        workflow, _ = self._workflow(monkeypatch, mode="background", delivery_error=delivery_error)
        await workflow._send_followup_to_sandbox("try this", [], message_id="msg-1")
        assert workflow._completion_failed_activity_type == "send_followup_to_sandbox"

        await workflow.complete_task("failed", "agent crashed")

        assert workflow._completion_error_type == "agent_reported"
        assert workflow._completion_failed_activity_type is None
        assert workflow._completion_failed_activity_retry_state is None

    @pytest.mark.parametrize("mode", ["interactive", "background"])
    async def test_active_session_cap_on_delivery_fails_the_run(self, monkeypatch, mode: str) -> None:
        delivery_error = ActivityError(
            "Activity task failed",
            scheduled_event_id=10,
            started_event_id=11,
            identity="worker-1",
            activity_type="send_followup_to_sandbox",
            activity_id="activity-1",
            retry_state=RetryState.NON_RETRYABLE_FAILURE,
        )
        delivery_error.__cause__ = ApplicationError(
            "You already have 2 cloud sandboxes running.", type="ActiveSessionCapError"
        )
        workflow, emitted = self._workflow(monkeypatch, mode=mode, delivery_error=delivery_error)
        await workflow.send_followup_message("try this", [], "msg-1")
        assert any(key.endswith(":msg-1") for key in workflow._accepted_message_ids)

        result = await workflow._send_followup_to_sandbox("try this", [], message_id="msg-1")

        assert result is None
        assert workflow._task_completed is True
        assert workflow._completion_status == "failed"
        assert workflow._completion_error_type == "ActiveSessionCapError"
        assert workflow._completion_error == "You already have 2 cloud sandboxes running."
        assert emitted == []
        assert not any(key.endswith(":msg-1") for key in workflow._accepted_message_ids)


async def test_agent_shadow_result_is_reported_separately(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    execute_activity = AsyncMock(return_value={"launched": True, "outcome": "ready", "observed_ready_ms": 12})
    track_event = AsyncMock()
    monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute_activity)
    monkeypatch.setattr(workflow_instance, "_track_workflow_event", track_event)

    await workflow_instance._collect_agent_shadow_result("sandbox-123")

    activity_input = execute_activity.call_args.args[1]
    assert activity_input.sandbox_id == "sandbox-123"
    assert activity_input.run_id == "run-id"
    track_event.assert_awaited_once_with(
        "agent_shadow_observed",
        {
            "run_id": "run-id",
            "task_id": "task-id",
            "sandbox_id": "sandbox-123",
            "launched": True,
            "outcome": "ready",
            "observed_ready_ms": 12,
            "production_ready_ms": None,
            "failure_class": None,
            "read_timed_out": None,
        },
    )


async def test_first_non_steering_command_records_dispatch_before_delivery(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    context = _build_context(github_integration_id=123)
    context.task_runtime = "pi"
    workflow_instance._context = context
    workflow_instance._agent_boot_interaction_telemetry_enabled = True
    calls: list[str] = []

    def schedule(event_name: str) -> None:
        calls.append(event_name)

    async def execute_activity(*_args, **_kwargs):
        calls.append("delivered")

    monkeypatch.setattr(workflow_instance, "_schedule_boot_milestone", schedule)
    monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute_activity)
    monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

    await workflow_instance._send_followup_to_sandbox("steer", [], message_id="steer-1", steer=True)
    await workflow_instance._send_followup_to_sandbox("first", [], message_id="message-1")
    await workflow_instance._send_followup_to_sandbox("second", [], message_id="message-2")

    assert calls == ["delivered", "agent_first_command_dispatched", "delivered", "delivered"]


async def test_pending_initial_command_records_dispatch_before_forwarding(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    context = _build_context(github_integration_id=123, state={"pending_user_message": "start"})
    context.task_runtime = "pi"
    workflow_instance._context = context
    workflow_instance._agent_boot_interaction_telemetry_enabled = True
    calls: list[str] = []

    def schedule(event_name: str) -> None:
        calls.append(event_name)

    async def execute_activity(*_args, **_kwargs):
        calls.append("forwarded")

    monkeypatch.setattr(workflow_instance, "_schedule_boot_milestone", schedule)
    monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute_activity)

    await workflow_instance._forward_pending_user_message()

    assert calls == ["agent_first_command_dispatched", "forwarded"]


async def test_first_agent_activity_signal_is_recorded_once(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    workflow_instance._agent_boot_interaction_telemetry_enabled = True
    schedule = Mock()
    monkeypatch.setattr(workflow_instance, "_schedule_boot_milestone", schedule)

    await workflow_instance.agent_activity_observed()
    await workflow_instance.agent_activity_observed()

    schedule.assert_called_once_with("agent_first_activity_observed")


async def test_boot_milestone_signal_before_context_is_dropped(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._agent_boot_interaction_telemetry_enabled = True
    schedule = Mock()
    monkeypatch.setattr(workflow_instance, "_schedule_boot_milestone", schedule)

    await workflow_instance.agent_activity_observed()
    await workflow_instance.agent_command_dispatched()

    schedule.assert_not_called()
    assert workflow_instance._first_agent_activity_recorded is False
    assert workflow_instance._first_command_dispatched_recorded is False


@pytest.mark.parametrize(
    ("agent_ready_at", "since_agent_ready_ms"),
    [
        (datetime(2026, 8, 28, 10, 0, 20, tzinfo=UTC), 1_000),
        (None, None),
    ],
)
async def test_boot_milestone_contains_only_timing_and_runtime_dimensions(
    monkeypatch, agent_ready_at, since_agent_ready_ms
):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    workflow_instance._sandbox_id_for_cleanup = "sandbox-123"
    workflow_instance._chain_started_at = datetime(2026, 8, 28, 10, 0, tzinfo=UTC)
    workflow_instance._agent_ready_at = agent_ready_at
    workflow_instance._boot_path = "overlap"
    workflow_instance._image_source = "base_image"
    track = AsyncMock()
    monkeypatch.setattr(workflow_instance, "_track_boot_milestone", track)
    record_histogram = Mock()
    monkeypatch.setattr(process_task_workflow_module, "record_agent_boot_milestone_ms", record_histogram)
    monkeypatch.setattr(
        process_task_workflow_module.workflow,
        "now",
        Mock(return_value=datetime(2026, 8, 28, 10, 0, 21, tzinfo=UTC)),
    )

    workflow_instance._schedule_boot_milestone("agent_first_command_dispatched")
    await workflow_instance._flush_boot_telemetry_tasks()

    assert workflow_instance._boot_telemetry_tasks == []
    track.assert_awaited_once_with(
        "agent_first_command_dispatched",
        {
            "run_id": "run-id",
            "task_id": "task-id",
            "sandbox_id": "sandbox-123",
            "elapsed_ms": 21_000,
            "since_agent_ready_ms": since_agent_ready_ms,
            "boot_path": "overlap",
            "runtime": "gvisor",
            "image_source": "base_image",
            "origin_product": None,
            "mode": "background",
            "task_runtime": "acp",
            "runtime_adapter": None,
            "provider": None,
            "sandbox_backend": "modal",
            "transport": "sse",
            "prewarmed": False,
        },
    )
    if since_agent_ready_ms is None:
        # The milestone beat readiness: the sample waits for the ready stamp and clamps to zero.
        record_histogram.assert_not_called()
        workflow_instance._agent_ready_at = datetime(2026, 8, 28, 10, 0, 25, tzinfo=UTC)
        workflow_instance._flush_boot_milestones_before_ready()
        workflow_instance._flush_boot_milestones_before_ready()
        expected_sample_ms = 0
    else:
        expected_sample_ms = since_agent_ready_ms
    record_histogram.assert_called_once_with(
        expected_sample_ms,
        milestone="agent_first_command_dispatched",
        origin_product=None,
        boot_path="overlap",
        runtime="gvisor",
        sandbox_backend="modal",
        runtime_adapter=None,
        prewarmed=False,
    )


@pytest.mark.timeout(5)
@pytest.mark.parametrize("scheduled_during_flush", [False, True])
async def test_flush_boot_telemetry_drains_finished_and_late_milestones(monkeypatch, scheduled_during_flush):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    workflow_instance._sandbox_id_for_cleanup = "sandbox-123"
    workflow_instance._chain_started_at = datetime(2026, 8, 28, 10, 0, tzinfo=UTC)
    workflow_instance._agent_ready_at = datetime(2026, 8, 28, 10, 0, 20, tzinfo=UTC)
    tracked: list[str] = []

    async def track(event_name: str, properties: dict[str, Any]) -> None:
        tracked.append(event_name)
        if scheduled_during_flush and event_name == "agent_first_command_dispatched":
            workflow_instance._schedule_boot_milestone("agent_first_activity_observed")

    monkeypatch.setattr(workflow_instance, "_track_boot_milestone", track)
    monkeypatch.setattr(process_task_workflow_module, "record_agent_boot_milestone_ms", Mock())
    monkeypatch.setattr(
        process_task_workflow_module.workflow,
        "now",
        Mock(return_value=datetime(2026, 8, 28, 10, 0, 21, tzinfo=UTC)),
    )

    workflow_instance._schedule_boot_milestone("agent_first_command_dispatched")
    if not scheduled_during_flush:
        (task,) = workflow_instance._boot_telemetry_tasks
        while not task.done():
            await asyncio.sleep(0)
    await workflow_instance._flush_boot_telemetry_tasks()

    assert workflow_instance._boot_telemetry_tasks == []
    expected = ["agent_first_command_dispatched"]
    if scheduled_during_flush:
        expected.append("agent_first_activity_observed")
    assert tracked == expected


@pytest.mark.parametrize(
    ("started_at", "patched", "expect_refresh", "expect_patch_checked"),
    [
        (datetime(2026, 12, 8, 12, 0, tzinfo=UTC), True, True, True),
        (datetime(2026, 12, 8, 12, 0, tzinfo=UTC), False, False, True),
        (datetime(2026, 12, 8, 14, 0, tzinfo=UTC), False, True, False),
    ],
)
async def test_read_access_credential_refresh_keeps_both_history_shapes_replayable(
    monkeypatch, started_at, patched, expect_refresh, expect_patch_checked
):
    instance = ProcessTaskWorkflow()
    instance._context = _build_context(github_integration_id=None, state={"github_read_access": True})
    patch_ids: list[str] = []

    def fake_patched(patch_id: str) -> bool:
        patch_ids.append(patch_id)
        return patched

    monkeypatch.setattr(process_task_workflow_module.workflow, "patched", fake_patched)
    monkeypatch.setattr(
        process_task_workflow_module.workflow, "info", Mock(return_value=SimpleNamespace(start_time=started_at))
    )
    monkeypatch.setattr(instance, "_run_credential_refresh_until_sandbox_gone", AsyncMock())

    refresh_task = instance._spawn_credential_refresh("sb-1")

    assert (refresh_task is not None) is expect_refresh
    assert (patch_ids == ["tasks-credential-refresh-read-access"]) is expect_patch_checked
    if refresh_task is not None:
        await refresh_task


@pytest.mark.parametrize("timing_enabled", [False, True])
@pytest.mark.parametrize(
    ("same_run_resume", "requested_at"),
    [(False, None), (True, None), (True, "2026-01-01T00:00:00.500000+00:00")],
)
@pytest.mark.parametrize("continued", [False, True])
async def test_shared_startup_boundaries_are_present_only_for_new_workflows(
    monkeypatch, timing_enabled, same_run_resume, requested_at, continued
):
    instance = ProcessTaskWorkflow()
    instance._context = _build_context(github_integration_id=123)
    instance._context.state = {
        "startup_requested_at": "2026-01-01T00:00:00+00:00",
        "same_run_resume": same_run_resume,
    }
    instance._context.startup_requested_at = requested_at
    instance._startup_worker_started_at = datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC) if timing_enabled else None
    instance._startup_context_loaded_at = datetime(2026, 1, 1, 0, 0, 3, tzinfo=UTC) if timing_enabled else None
    now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=UTC)
    instance._chain_started_at = datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC)
    instance._agent_ready_at = now
    if continued:
        resumed = instance._build_resumed_input(ProcessTaskInput(run_id="run-id"), sandbox_id="sb-1")
        restored = ProcessTaskWorkflow()
        restored._context = instance._context
        assert resumed.resumed_sandbox is not None
        restored._restore_resumed_state(resumed.resumed_sandbox)
        instance = restored
    track = AsyncMock()
    monkeypatch.setattr(instance, "_track_boot_milestone", track)
    monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=now))
    monkeypatch.setattr(
        process_task_workflow_module.workflow,
        "info",
        Mock(return_value=SimpleNamespace(start_time=now if continued else instance._chain_started_at)),
    )
    monkeypatch.setattr(process_task_workflow_module, "record_agent_boot_milestone_ms", Mock())

    instance._schedule_boot_milestone("agent_first_activity_observed")
    await instance._flush_boot_telemetry_tasks()

    properties = track.call_args.args[1]
    if timing_enabled:
        assert properties["startup_requested_at"] == (requested_at if same_run_resume else "2026-01-01T00:00:00+00:00")
        assert properties["workflow_accepted_at"] == "2026-01-01T00:00:01+00:00"
        assert properties["worker_started_at"] == "2026-01-01T00:00:02+00:00"
        assert properties["context_loaded_at"] == "2026-01-01T00:00:03+00:00"
        assert properties["observed_at"] == now.isoformat()
        if same_run_resume and requested_at is None:
            assert "since_startup_requested_ms" not in properties
            assert "handoff_ms" not in properties
        else:
            assert properties["since_startup_requested_ms"] == (9500 if same_run_resume else 10000)
            assert properties["handoff_ms"] == (500 if same_run_resume else 1000)
        assert properties["worker_wait_ms"] == 1000
        assert properties["task_setup_ms"] == 1000
    else:
        assert "startup_requested_at" not in properties
        assert "observed_at" not in properties
        assert "since_startup_requested_ms" not in properties


@pytest.mark.parametrize(
    ("origin_product", "team_id", "provisioning_fallback_reason", "expected_custom_image_id"),
    [
        ("signals_scout", 314, None, "image-id"),  # platform start the alert must exclude
        ("user_created", 42, None, "image-id"),  # customer start the alert must count
        ("user_created", 42, "boot_failed", None),
    ],
)
async def test_sandbox_started_carries_run_attribution(
    origin_product, team_id, provisioning_fallback_reason, expected_custom_image_id, monkeypatch
):
    # The sandboxes-started alert filters platform work out by origin_product, and
    # cross-references team_id and task_run_id. Dropping any of them from this payload
    # blinds the alert to who a sandbox belongs to, so lock the three fields in.
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = dataclasses.replace(
        _build_context(github_integration_id=123, origin_product=origin_product),
        team_id=team_id,
        state={"custom_image_id": "image-id"},
    )

    monkeypatch.setattr(workflow_instance, "_update_task_run_status", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_emit_progress", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_post_slack_update", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_run_wizard_if_configured", AsyncMock(return_value=0))
    monkeypatch.setattr(
        workflow_instance,
        "_get_sandbox_for_repository",
        AsyncMock(
            return_value=SimpleNamespace(
                sandbox_id="sandbox-123",
                boot_path="cold",
                image_source="base_image",
                used_snapshot=False,
                create_ms=1,
                clone_ms=2,
                checkout_ms=3,
                launch_ms=4,
                agent_prepare_ms=5,
                agent_invoke_ms=6,
                agent_server_launched=False,
                agent_shadow_launched=False,
                custom_image_fallback_reason=provisioning_fallback_reason,
            )
        ),
    )
    monkeypatch.setattr(
        workflow_instance,
        "_start_agent_server",
        AsyncMock(
            return_value=SimpleNamespace(
                sandbox_url="https://sandbox.example",
                connect_token="token",
                boot_total_ms=100,
                prepare_ms=None,
                invoke_ms=None,
                health_poll_ms=None,
                ready_wait_ms=None,
                session_init_ms=None,
                boot_phases_ms={"launcher_to_process": 7},
                shadow_launched=False,
            )
        ),
    )
    tracked: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        workflow_instance,
        "_track_workflow_event",
        AsyncMock(side_effect=lambda event, props: tracked.append((event, props))),
    )
    monkeypatch.setattr(process_task_workflow_module.workflow, "patched", Mock(return_value=True))

    await workflow_instance._provision_and_start_agent(ProcessTaskInput(run_id="run-id"), "run-id")

    sandbox_started = next(props for event, props in tracked if event == "sandbox_started")
    assert sandbox_started["origin_product"] == origin_product
    assert sandbox_started["team_id"] == team_id
    assert sandbox_started["task_run_id"] == "run-id"
    assert sandbox_started["agent_launcher_to_process_ms"] == 7
    assert sandbox_started["custom_image_id"] == expected_custom_image_id


@pytest.mark.parametrize(
    ("sandbox_fails", "status_fails", "expected_error", "expected_events"),
    [
        (True, False, "sandbox failed", ["status:in_progress", "sandbox", "slack"]),
        (False, True, "status write failed", ["status:in_progress"]),
    ],
)
async def test_background_slack_and_track_gates_provisioning_on_the_status_write(
    sandbox_fails, status_fails, expected_error, expected_events, monkeypatch
):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    events: list[str] = []

    async def update_status(status: str) -> None:
        events.append(f"status:{status}")
        if status_fails:
            raise ApplicationError("status write failed")

    async def get_sandbox() -> Mock:
        events.append("sandbox")
        if sandbox_fails:
            raise ApplicationError("sandbox failed")
        return Mock()

    async def post_slack_update() -> None:
        await asyncio.sleep(0)
        events.append("slack")

    monkeypatch.setattr(workflow_instance, "_update_task_run_status", update_status)
    monkeypatch.setattr(workflow_instance, "_get_sandbox_for_repository", get_sandbox)
    monkeypatch.setattr(workflow_instance, "_emit_progress", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_post_slack_update", post_slack_update)
    monkeypatch.setattr(workflow_instance, "_track_workflow_event", AsyncMock())
    monkeypatch.setattr(process_task_workflow_module.workflow, "patched", Mock(return_value=True))

    with pytest.raises(ApplicationError, match=expected_error):
        await workflow_instance._provision_and_start_agent(ProcessTaskInput(run_id="run-id"), "run-id")

    assert events == expected_events


async def test_background_slack_and_track_cancellation_does_not_wait_on_stalled_startup_steps(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    stalled = asyncio.Event()

    async def stalled_slack_post() -> None:
        await stalled.wait()

    async def cancelled_sandbox() -> Mock:
        raise asyncio.CancelledError

    monkeypatch.setattr(workflow_instance, "_update_task_run_status", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_get_sandbox_for_repository", cancelled_sandbox)
    monkeypatch.setattr(workflow_instance, "_emit_progress", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_post_slack_update", stalled_slack_post)
    monkeypatch.setattr(workflow_instance, "_track_workflow_event", AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(workflow_instance._get_sandbox_alongside_pre_provision_steps("run-id"), timeout=1)


async def test_background_slack_and_track_holds_slack_setup_steps_until_the_relay_starts(monkeypatch):
    workflow_instance = ProcessTaskWorkflow()
    workflow_instance._context = _build_context(github_integration_id=123)
    workflow_instance._slack_thread_context = {"channel": "C1"}
    events: list[str] = []

    async def update_status(status: str) -> None:
        await asyncio.sleep(0)
        events.append("status")

    async def start_relay(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(0)
        workflow_instance._current_slack_relay_workflow_id = "relay-id"
        events.append("relay")

    async def get_sandbox() -> Mock:
        workflow_instance._forward_slack_setup_step("sandbox", "completed", "Sandbox ready")
        return Mock()

    handle = Mock(signal=AsyncMock(side_effect=lambda *args: events.append("signal")))
    monkeypatch.setattr(workflow_instance, "_update_task_run_status", update_status)
    monkeypatch.setattr(workflow_instance, "_start_slack_agent_design_relay", start_relay)
    monkeypatch.setattr(workflow_instance, "_resolve_agent_design_flag", AsyncMock(return_value=True))
    monkeypatch.setattr(workflow_instance, "_get_sandbox_for_repository", get_sandbox)
    monkeypatch.setattr(workflow_instance, "_emit_progress", AsyncMock())
    monkeypatch.setattr(workflow_instance, "_track_workflow_event", AsyncMock())
    monkeypatch.setattr(
        process_task_workflow_module.workflow, "get_external_workflow_handle", Mock(return_value=handle)
    )

    await workflow_instance._get_sandbox_alongside_pre_provision_steps("run-id")
    setup_chain = workflow_instance._slack_setup_chain
    assert setup_chain is not None
    await setup_chain

    assert events == ["status", "relay", "signal"]


@pytest.mark.django_db
class TestProcessTaskWorkflowUnit:
    @pytest.fixture(autouse=True)
    def _workflow_patches_applied(self, monkeypatch):
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", Mock(return_value=True))

    @pytest.mark.parametrize("supported", [False, True])
    async def test_git_egress_starts_refresh_without_task_integration_ids(self, monkeypatch, supported: bool) -> None:
        wf = ProcessTaskWorkflow()
        wf._context = _build_context(github_integration_id=None)
        wf._context.agent_egress_git_reads = True
        wf._git_egress_supported = supported
        delivered: list[RefreshSandboxCredentialsInput] = []

        async def execute(activity_fn, input, **kwargs):
            assert activity_fn is refresh_sandbox_credentials
            delivered.append(input)
            return RefreshSandboxCredentialsOutput(next_refresh_seconds=1200, refreshed_kinds=[], task_gone=True)

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute)
        monkeypatch.setattr(process_task_workflow_module.workflow, "sleep", AsyncMock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logging.getLogger(__name__))
        task = wf._spawn_credential_refresh("sb-git")
        if supported:
            assert task is not None
            await task
            assert delivered == [RefreshSandboxCredentialsInput(context=wf.context, sandbox_id="sb-git")]
        else:
            assert task is None
            assert delivered == []

    @pytest.mark.parametrize("required", [False, True])
    @pytest.mark.parametrize("outcome", ["failed", "ended", "parent_cancelled"])
    async def test_required_git_relay_loss_ends_the_run(self, monkeypatch, required: bool, outcome: str) -> None:
        wf = ProcessTaskWorkflow()
        wf._context = _build_context(github_integration_id=None)
        wf._context.agent_egress_git_reads = required
        wf._git_egress_supported = True
        wf._context.agent_egress_observation_config = "/run/egress/enrollment.json"

        async def child(*args, **kwargs):
            if outcome == "failed":
                raise RuntimeError("renewal failed after readiness")
            if outcome == "parent_cancelled":
                raise asyncio.CancelledError
            return {}

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child)
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="test"))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logging.getLogger(__name__))
        if outcome == "parent_cancelled":
            with pytest.raises(asyncio.CancelledError):
                await wf._observe_egress("sb-git")
        else:
            await wf._observe_egress("sb-git")
        assert wf._task_completed is (required and outcome != "parent_cancelled")
        if wf._task_completed:
            assert wf._completion_status == "failed"
            assert wf._completion_error_type == "agent_egress_unavailable"
            assert wf._completion_error == "Git egress connection was lost"

    @pytest.mark.parametrize("origin", ["signals_scout", "signal_report", "signals_chat", "scout_suggestions"])
    @pytest.mark.parametrize("patched", [False, True])
    def test_trial_quota_rechecks_cover_non_pr_work_with_replay_gate(
        self, origin: str, patched: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wf = ProcessTaskWorkflow()
        wf._context = dataclasses.replace(
            _build_context(github_integration_id=None),
            origin_product=origin,
            create_pr=False,
            state={"self_driving_funding": {"funding": "trial"}},
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda name: patched)
        assert wf._self_driving_quota_recheck_scheduled() is patched

    @pytest.mark.parametrize("create_pr, state", [(False, {}), (True, {"billing_product": "posthog_ai"})])
    def test_quota_recheck_not_scheduled_outside_automatic_implementation(self, create_pr, state):
        wf = ProcessTaskWorkflow()
        wf._context = dataclasses.replace(
            _build_context(github_integration_id=None), origin_product="signal_report", create_pr=create_pr, state=state
        )
        assert wf._self_driving_quota_recheck_scheduled() is False

    @pytest.mark.parametrize(
        "enrollment, patched, remaining_seconds, timeout_seconds",
        [
            (True, True, 3600, 3660),
            (True, True, -1, 60),
            (True, True, None, 900),
            (True, False, 3600, 900),
            (False, True, 3600, 900),
        ],
    )
    async def test_egress_child_deadline_matches_its_sandbox(
        self,
        monkeypatch: pytest.MonkeyPatch,
        enrollment: bool,
        patched: bool,
        remaining_seconds: int | None,
        timeout_seconds: int,
    ) -> None:
        now = datetime(2030, 1, 1, tzinfo=UTC)
        deadline = None if remaining_seconds is None else now + timedelta(seconds=remaining_seconds)
        requests: list[tuple[AgentEgressProbeInput, timedelta]] = []

        async def child_workflow(workflow_fn: object, input: AgentEgressProbeInput, **kwargs: object) -> dict[int, int]:
            timeout = kwargs["execution_timeout"]
            assert isinstance(timeout, timedelta)
            requests.append((input, timeout))
            return {}

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child_workflow)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logging.getLogger(__name__))
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", lambda: now)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda name: patched)
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="egress-test")
        )
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        workflow._context.agent_egress_observation_config = "/run/egress/observation.json"
        workflow._context.agent_egress_enrollment_enabled = enrollment
        workflow._sandbox_ttl_expires_at = deadline

        await workflow._observe_egress("sandbox-123")

        assert requests == [
            (
                AgentEgressProbeInput(
                    config_path="/run/egress/observation.json",
                    team_id=1,
                    run_id="run-id",
                    sandbox_id="sandbox-123",
                    enrollment=enrollment,
                    sandbox_expires_at=deadline.timestamp()
                    if deadline is not None and enrollment and patched
                    else None,
                ),
                timedelta(seconds=timeout_seconds),
            )
        ]

    @pytest.mark.parametrize("mode", ["disabled", "observation", "enrollment"])
    @pytest.mark.parametrize("terminal_status", [None, "completed", "cancelled", "failed"])
    async def test_final_sandbox_cleanup_completes_the_run_stream(
        self, monkeypatch, mode: str, terminal_status: str | None
    ):
        cleanup_inputs: list[CleanupSandboxInput] = []
        events: list[str] = []
        observing = asyncio.Event()

        async def child_workflow(workflow_fn, input: AgentEgressProbeInput, **kwargs):
            assert input == AgentEgressProbeInput(
                config_path="/run/egress/observation.json",
                team_id=1,
                run_id="run-id",
                sandbox_id="sandbox-123",
                enrollment=mode == "enrollment",
            )
            assert kwargs["cancellation_type"] == ChildWorkflowCancellationType.WAIT_CANCELLATION_COMPLETED
            assert kwargs["parent_close_policy"] == ParentClosePolicy.REQUEST_CANCEL
            observing.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("revoke")

        async def fake_execute_activity(activity_fn, activity_input, **kwargs):
            if activity_fn is update_task_run_status:
                assert mode == "disabled" or "revoke" in events
                events.append("terminal")
                return
            assert activity_fn is cleanup_sandbox
            cleanup_inputs.append(activity_input)
            events.append("destroy")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_child_workflow", child_workflow)
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", uuid.uuid4)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda name: True)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", lambda: SimpleNamespace(task_queue="egress-test")
        )
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        if mode != "disabled":
            workflow._context.agent_egress_observation_config = "/run/egress/observation.json"
            workflow._context.agent_egress_enrollment_enabled = mode == "enrollment"
            workflow._agent_egress_observation_task = asyncio.create_task(workflow._observe_egress("sandbox-123"))
            await asyncio.wait_for(observing.wait(), timeout=5)

        if terminal_status:
            await workflow._update_task_run_status(terminal_status)
        await workflow._cleanup_sandbox("sandbox-123", complete_stream=True)

        assert events == (["revoke"] if mode != "disabled" else []) + (["terminal"] if terminal_status else []) + [
            "destroy"
        ]
        assert cleanup_inputs == [
            CleanupSandboxInput(
                sandbox_id="sandbox-123",
                run_id="run-id",
                complete_stream_on_cleanup=True,
            )
        ]

    async def test_final_sandbox_cleanup_completes_stream_after_cleanup_retries_fail(self, monkeypatch):
        activity_calls: list[object] = []

        async def fake_execute_activity(activity_fn, activity_input, **kwargs):
            activity_calls.append(activity_fn)
            if activity_fn is cleanup_sandbox:
                raise RuntimeError("destroy failed")
            assert activity_fn is complete_run_stream
            assert activity_input == CompleteRunStreamInput(run_id="run-id")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)

        with pytest.raises(RuntimeError, match="destroy failed"):
            await workflow._cleanup_sandbox("sandbox-123", complete_stream=True)

        assert activity_calls == [cleanup_sandbox, complete_run_stream]

    async def test_finalizes_run_stream_without_a_sandbox(self, monkeypatch):
        stream_inputs: list[CompleteRunStreamInput] = []

        async def fake_execute_activity(activity_fn, activity_input, **kwargs):
            assert activity_fn is complete_run_stream
            stream_inputs.append(activity_input)

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        workflow = ProcessTaskWorkflow()

        await workflow._complete_run_stream("run-id")

        assert stream_inputs == [CompleteRunStreamInput(run_id="run-id")]

    async def test_send_followup_message_can_arrive_before_context_is_loaded(self, monkeypatch):
        logger = Mock()
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logger)
        workflow = ProcessTaskWorkflow()

        await workflow.send_followup_message("first", ["artifact-1"])
        await workflow.send_steer_message("second", ["artifact-2"])
        await workflow.send_followup_message("legacy-steer", ["artifact-3"], True)

        assert workflow._pending_followups == [
            PendingFollowup(message="first", artifact_ids=["artifact-1"]),
            PendingFollowup(message="second", artifact_ids=["artifact-2"], steer=True, sequence=1),
            PendingFollowup(message="legacy-steer", artifact_ids=["artifact-3"], steer=True, sequence=2),
        ]
        assert workflow._pending_followup is None
        logger.info.assert_any_call(
            "send_followup_signal_received",
            extra={
                "run_id": None,
                "message_length": 5,
                "artifact_count": 1,
            },
        )
        logger.info.assert_any_call(
            "send_followup_signal_received",
            extra={
                "run_id": None,
                "message_length": 6,
                "artifact_count": 1,
            },
        )
        assert logger.info.call_count == 3

    @pytest.mark.parametrize(
        "state, expected",
        [
            ({"mode": "interactive", "pending_user_message": "this is nice"}, False),
            ({"mode": "background", "pending_user_message": "this is nice"}, True),
            (
                {
                    "mode": "background",
                    "pending_user_message": "this is nice",
                    "resume_from_run_id": "previous-run-id",
                },
                False,
            ),
        ],
    )
    def test_should_forward_pending_message(self, state: dict, expected: bool):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state=state,
        )

        assert workflow._should_forward_pending_user_message() is expected

    @pytest.mark.parametrize(
        "payload, expected_prewarmed",
        [
            ({"run_id": "r1"}, False),
            ({"run_id": "r1", "prewarmed": False}, False),
            ({"run_id": "r1", "prewarmed": True}, True),
        ],
    )
    def test_parse_inputs_reads_prewarmed(self, payload: dict, expected_prewarmed: bool):
        parsed = ProcessTaskWorkflow.parse_inputs([json.dumps(payload)])
        assert parsed.prewarmed is expected_prewarmed

    def test_parse_inputs_rebuilds_babysit_journal_from_resumed_sandbox(self):
        payload = {
            "run_id": "r1",
            "resumed_sandbox": {
                "sandbox_id": "s1",
                "sandbox_url": "https://sandbox",
                "connect_token": None,
                "ci_repetitions": 0,
                "pr_fingerprint": None,
                "pr_progress_emitted": False,
                "first_user_message_received": False,
                "is_agent_design_enabled": False,
                "last_active_time": None,
                "babysit_journal": {
                    "threads": {"T1": "C1"},
                    "comment_ids": ["M1"],
                    "head_sha": "abc",
                    "head_keys": ["CI/backend"],
                },
            },
        }

        parsed = ProcessTaskWorkflow.parse_inputs([json.dumps(payload)])

        # Must come back as a BabysitJournal, not a raw dict, so the next babysit poll can
        # call .attention() on it instead of raising AttributeError.
        assert parsed.resumed_sandbox is not None
        journal = parsed.resumed_sandbox.babysit_journal
        assert isinstance(journal, BabysitJournal)
        assert journal.threads == {"T1": "C1"}

    def test_warm_idle_timeout_is_shorter_than_active_inactivity(self):
        assert WARM_IDLE_TIMEOUT < timedelta(seconds=INACTIVITY_TIMEOUT_USER_SECONDS)

    @pytest.mark.parametrize(
        "end_of_turn_received, expected_seconds",
        [(None, 120), (False, IN_FLIGHT_TURN_IDLE_TIMEOUT_SECONDS), (True, 120)],
    )
    async def test_wait_for_event_holds_a_short_idle_window_open_mid_turn(
        self, monkeypatch, end_of_turn_received, expected_seconds
    ):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123, state={"inactivity_timeout_seconds": 120}, create_pr=False
        )
        workflow._end_of_turn_received = end_of_turn_received
        inactivity_mock = AsyncMock(return_value=process_task_workflow_module.TaskEvent.TIMEOUT_REACHED)

        async def never():
            await asyncio.sleep(3600)

        monkeypatch.setattr(workflow, "_wait_for_inactivity", inactivity_mock)
        monkeypatch.setattr(workflow, "_wait_for_task_external_event", AsyncMock(side_effect=never))
        monkeypatch.setattr(process_task_workflow_module.workflow, "wait", asyncio.wait)
        monkeypatch.setattr(process_task_workflow_module.workflow, "set_current_details", Mock())

        assert await workflow._wait_for_event() == process_task_workflow_module.TaskEvent.TIMEOUT_REACHED
        assert inactivity_mock.await_args is not None
        assert inactivity_mock.await_args.args[0] == timedelta(seconds=expected_seconds)

    @pytest.mark.parametrize(
        "minutes_since_active, expected_sleep_seconds",
        [(25, 300), (35, None), (None, 1800)],
    )
    async def test_a_non_activity_wake_does_not_restart_the_inactivity_timer(
        self, monkeypatch, minutes_since_active, expected_sleep_seconds
    ):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        workflow = ProcessTaskWorkflow()
        if minutes_since_active is not None:
            workflow._last_active_time = now - timedelta(minutes=minutes_since_active)
        sleep_mock = AsyncMock()
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=now))
        monkeypatch.setattr(process_task_workflow_module.workflow, "sleep", sleep_mock)

        result = await workflow._wait_for_inactivity(timedelta(minutes=30))

        assert result == process_task_workflow_module.TaskEvent.TIMEOUT_REACHED
        if expected_sleep_seconds is None:
            sleep_mock.assert_not_awaited()
        else:
            sleep_mock.assert_awaited_once_with(expected_sleep_seconds)
        assert workflow._last_active_time is not None

    async def test_an_overdue_inactivity_timeout_yields_to_a_queued_signal(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, create_pr=False)
        monkeypatch.setattr(
            workflow,
            "_wait_for_inactivity",
            AsyncMock(return_value=process_task_workflow_module.TaskEvent.TIMEOUT_REACHED),
        )
        monkeypatch.setattr(
            workflow,
            "_wait_for_task_external_event",
            AsyncMock(return_value=process_task_workflow_module.TaskEvent.SIGNAL_RECEIVED),
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "wait", asyncio.wait)
        monkeypatch.setattr(process_task_workflow_module.workflow, "set_current_details", Mock())

        assert await workflow._wait_for_event() == process_task_workflow_module.TaskEvent.SIGNAL_RECEIVED

    async def test_turn_end_wakes_the_wait(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)

        await workflow.agent_state_changed(False)

        assert workflow._end_of_turn_received is True
        assert workflow._turn_ended_received is True

        async def fake_wait_condition(condition):
            assert condition()

        monkeypatch.setattr(process_task_workflow_module.workflow, "wait_condition", fake_wait_condition)
        assert await workflow._wait_for_task_external_event() == process_task_workflow_module.TaskEvent.SIGNAL_RECEIVED

    async def test_a_late_heartbeat_does_not_reopen_an_ended_turn(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        monkeypatch.setattr(process_task_workflow_module.workflow, "wait_condition", AsyncMock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))

        await workflow.agent_state_changed(False)
        await workflow.heartbeat(agent_active=True)

        assert workflow._end_of_turn_received is True
        assert workflow._agent_lost_mid_turn() is False

    @pytest.mark.parametrize(
        "agent_active, expected",
        [(True, True), (None, True), (False, False)],
    )
    async def test_an_open_turn_is_a_lost_agent_only_with_evidence(self, agent_active, expected):
        workflow = ProcessTaskWorkflow()
        workflow._end_of_turn_received = False
        workflow._agent_active = agent_active

        assert workflow._agent_lost_mid_turn() is expected

    @pytest.mark.parametrize(
        "origin_product, expected",
        [("workflow", True), ("slack", False), ("user_created", False), (None, False)],
    )
    async def test_only_a_workflow_run_fails_on_a_lost_agent(self, origin_product, expected):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, origin_product=origin_product)
        workflow._end_of_turn_received = False

        assert workflow._agent_lost_exit_is_failure() is expected

    @pytest.mark.parametrize(
        "outcome, expected",
        [(None, False), (STEER_DECLINED_OUTCOME, True), (RuntimeError("Sandbox session is dead"), True)],
    )
    async def test_a_delivered_followup_opens_the_turn_before_any_heartbeat(self, monkeypatch, outcome, expected):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        workflow._end_of_turn_received = True
        # Stale evidence from the turn that just closed — a second turn opening on an
        # ingest-only run must not inherit it, or a lost agent later this turn is hidden.
        workflow._agent_active = False
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", Mock(return_value="uuid"))
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        activity = AsyncMock(side_effect=outcome) if isinstance(outcome, Exception) else AsyncMock(return_value=outcome)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", activity)

        await workflow._send_followup_to_sandbox("go", [])

        assert workflow._end_of_turn_received is expected
        assert workflow._agent_active is (None if outcome is None else False)

    @pytest.mark.parametrize(
        "outcome, completes_after_delivery, expected_status",
        [
            (None, False, "completed"),
            (TURN_IN_FLIGHT_OUTCOME, False, "failed"),
            (TURN_IN_FLIGHT_OUTCOME, True, "completed"),
        ],
    )
    async def test_followup_delivery_distinguishes_an_open_turn_from_an_earlier_completion(
        self,
        monkeypatch: pytest.MonkeyPatch,
        outcome: str | None,
        completes_after_delivery: bool,
        expected_status: str,
    ) -> None:
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, origin_product="workflow")
        workflow._context.sandbox_rotation_enabled = True
        workflow._end_of_turn_received = True
        workflow._agent_active = False

        async def deliver_after_turn_completes(*_args: object, **_kwargs: object) -> str | None:
            await workflow.agent_state_changed(False)
            await workflow.agent_turn_completed(True)
            await workflow.heartbeat(True)
            return outcome

        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "uuid4", Mock(return_value="uuid"))
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", deliver_after_turn_completes)

        await workflow._send_followup_to_sandbox("go", [])

        if outcome == TURN_IN_FLIGHT_OUTCOME:
            assert workflow._sandbox_rotation_block_reason() == "turn_open"
        if completes_after_delivery:
            await workflow.agent_state_changed(False)
            await workflow.agent_turn_completed(True)

        await workflow._mark_sandbox_gone()

        assert workflow._completion_status == expected_status
        assert workflow._end_of_turn_received is (expected_status == "completed")
        assert workflow._agent_active is (False if expected_status == "completed" else None)

    async def test_credential_refresh_exit_marks_sandbox_gone(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        logger = Mock()

        async def refresh_loop(context, sandbox_id, on_sandbox_gone):
            on_sandbox_gone("killed with exit code 137, usually because it ran out of memory")
            return CredentialRefreshExitReason.SANDBOX_GONE

        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logger)
        monkeypatch.setattr(process_task_workflow_module, "run_credential_refresh_loop", refresh_loop)

        await workflow._run_credential_refresh_until_sandbox_gone("sandbox-123")
        await workflow._mark_sandbox_gone()

        assert workflow._sandbox_gone is True
        assert workflow._completion_error == (
            "Sandbox stopped: killed with exit code 137, usually because it ran out of memory. Resume to continue."
        )
        logger.warning.assert_called_once_with(
            "sandbox_gone_detected",
            extra={"run_id": "run-id", "sandbox_id": "sandbox-123"},
        )

    @pytest.mark.parametrize(
        "lookup_result, expected_error",
        [
            ("timed out", "Sandbox stopped: timed out. Resume to continue."),
            (RuntimeError("lookup failed"), "Sandbox stopped; resume to continue"),
        ],
    )
    async def test_relay_sandbox_loss_records_the_sandbox_exit_reason(self, monkeypatch, lookup_result, expected_error):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        lookups: list[str] = []

        async def fake_execute_activity(activity_fn, activity_input, **_kwargs):
            if activity_fn is process_task_workflow_module.get_sandbox_exit_reason:
                lookups.append(activity_input.sandbox_id)
                if isinstance(lookup_result, Exception):
                    raise lookup_result
                return lookup_result
            return True

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        await workflow._relay_sandbox_events("https://sandbox.example", "connect-token", sandbox_id="sandbox-123")

        assert workflow._sandbox_gone is True
        assert lookups == []

        await workflow._mark_sandbox_gone()

        assert lookups == ["sandbox-123"]
        assert workflow._completion_error == expected_error

    async def test_completion_signal_during_the_exit_reason_lookup_wins(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        workflow._sandbox_gone = True
        workflow._sandbox_exit_reason_lookup_id = "sandbox-123"

        async def fake_execute_activity(_activity_fn, _activity_input, **_kwargs):
            await workflow.complete_task(status="cancelled", error_message="Stopped by user")
            return "timed out"

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        await workflow._mark_sandbox_gone()

        assert workflow._completion_status == "cancelled"
        assert workflow._completion_error == "Stopped by user"
        assert workflow._completion_timeout_marker is None

    async def test_credential_refresh_credentials_unavailable_does_not_mark_sandbox_gone(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        logger = Mock()
        refresh_loop_mock = AsyncMock(return_value=CredentialRefreshExitReason.CREDENTIALS_UNAVAILABLE)

        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logger)
        monkeypatch.setattr(process_task_workflow_module, "run_credential_refresh_loop", refresh_loop_mock)

        await workflow._run_credential_refresh_until_sandbox_gone("sandbox-123")

        assert workflow._sandbox_gone is False
        logger.warning.assert_called_once_with(
            "credential_refresh_stopped_credentials_unavailable",
            extra={"run_id": "run-id", "sandbox_id": "sandbox-123"},
        )

    @pytest.mark.parametrize("organization_blocked", [False, True])
    async def test_run_cleans_up_sandbox_when_provisioning_fails_after_creation(
        self, monkeypatch, organization_blocked
    ):
        workflow = ProcessTaskWorkflow()
        get_task_processing_context_mock = AsyncMock(return_value=_build_context(github_integration_id=123))
        update_task_run_status_mock = AsyncMock()
        track_workflow_event_mock = AsyncMock()
        post_slack_update_mock = AsyncMock()
        read_sandbox_logs_mock = AsyncMock()
        cleanup_sandbox_mock = AsyncMock()
        create_resume_snapshot_mock = AsyncMock()

        monkeypatch.setattr(workflow, "_get_task_processing_context", get_task_processing_context_mock)
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", track_workflow_event_mock)
        monkeypatch.setattr(workflow, "_post_slack_update", post_slack_update_mock)
        monkeypatch.setattr(workflow, "_read_sandbox_logs", read_sandbox_logs_mock)
        monkeypatch.setattr(workflow, "_cleanup_sandbox", cleanup_sandbox_mock)
        monkeypatch.setattr(workflow, "_create_resume_snapshot", create_resume_snapshot_mock)
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())

        async def fail_after_sandbox_creation() -> GetSandboxForRepositoryOutput:
            workflow._sandbox_id_for_cleanup = "sandbox-123"
            if organization_blocked:
                raise ActivityError(
                    "Activity task failed",
                    scheduled_event_id=10,
                    started_event_id=11,
                    identity="worker",
                    activity_type="start_agent_server",
                    activity_id="activity",
                    retry_state=RetryState.NON_RETRYABLE_FAILURE,
                ) from ApplicationError(
                    "This organization is scheduled for deletion.",
                    type="OrganizationExecutionError",
                    non_retryable=True,
                )
            raise RuntimeError("clone failed")

        monkeypatch.setattr(workflow, "_get_sandbox_for_repository", fail_after_sandbox_creation)

        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is False
        assert result.error == (
            "This organization is scheduled for deletion." if organization_blocked else "clone failed"
        )
        update_task_run_status_mock.assert_awaited_with(
            "failed",
            error_message=result.error,
            run_id="run-id",
            error_type="OrganizationExecutionError" if organization_blocked else "RuntimeError",
            failed_activity_type="start_agent_server" if organization_blocked else None,
            failed_activity_retry_state="NON_RETRYABLE_FAILURE" if organization_blocked else None,
        )
        assert result.sandbox_id == "sandbox-123"
        read_sandbox_logs_mock.assert_awaited_once_with("sandbox-123")
        cleanup_sandbox_mock.assert_awaited_once_with("sandbox-123", complete_stream=True)

    async def test_run_refuses_local_environment_run_without_touching_it(self, monkeypatch):
        # If a local (desktop-driven) run is ever cloud-dispatched again (e.g. the reconciler's
        # environment filter regresses), the workflow must bail out without provisioning anything
        # and — critically — without flipping the live local session's status.
        workflow = ProcessTaskWorkflow()
        update_task_run_status_mock = AsyncMock()
        get_sandbox_mock = AsyncMock()

        monkeypatch.setattr(
            workflow,
            "_get_task_processing_context",
            AsyncMock(return_value=_build_context(github_integration_id=None, environment="local")),
        )
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_get_sandbox_for_repository", get_sandbox_mock)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is False
        assert "local" in (result.error or "")
        update_task_run_status_mock.assert_not_awaited()
        get_sandbox_mock.assert_not_awaited()

    @pytest.mark.parametrize("resumed, patched", [(False, True), (True, True), (True, False)])
    async def test_run_marks_failed_when_context_load_fails(self, monkeypatch, resumed: bool, patched: bool):
        workflow = ProcessTaskWorkflow()
        get_task_processing_context_mock = AsyncMock(side_effect=RuntimeError("database connection closed"))
        update_task_run_status_mock = AsyncMock()
        track_workflow_event_mock = AsyncMock()
        post_slack_update_mock = AsyncMock()
        execute_activity = AsyncMock()

        monkeypatch.setattr(workflow, "_get_task_processing_context", get_task_processing_context_mock)
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", track_workflow_event_mock)
        monkeypatch.setattr(workflow, "_post_slack_update", post_slack_update_mock)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", execute_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "in_workflow", lambda: resumed)
        monkeypatch.setattr(process_task_workflow_module.workflow, "patched", lambda _marker: patched)

        resumed_sandbox = (
            ResumedSandboxState(
                sandbox_id="sandbox-123",
                sandbox_url="https://sandbox.example.com",
                connect_token=None,
                ci_repetitions=0,
                stream_generation="resumed-generation",
                pr_fingerprint=None,
                pr_progress_emitted=False,
                first_user_message_received=False,
                is_agent_design_enabled=False,
                last_active_time=None,
            )
            if resumed
            else None
        )
        result = await workflow.run(
            ProcessTaskInput(run_id="run-id", stream_generation="resumed-generation", resumed_sandbox=resumed_sandbox)
        )

        assert result.success is False
        assert result.error == "database connection closed"
        assert result.sandbox_id == ("sandbox-123" if resumed and patched else None)
        update_task_run_status_mock.assert_awaited_once_with(
            "failed",
            error_message="database connection closed",
            run_id="run-id",
            error_type="RuntimeError",
            failed_activity_type=None,
            failed_activity_retry_state=None,
        )
        track_workflow_event_mock.assert_not_awaited()
        post_slack_update_mock.assert_not_awaited()
        if resumed and patched:
            assert execute_activity.call_args.args[0] is cleanup_sandbox
            assert execute_activity.call_args.args[1] == CleanupSandboxInput(
                sandbox_id="sandbox-123",
                run_id="run-id",
                complete_stream_on_cleanup=True,
                stream_generation="resumed-generation",
            )
        else:
            assert execute_activity.call_args.args[1] == CompleteRunStreamInput(
                run_id="run-id", stream_generation="resumed-generation"
            )

    @pytest.mark.parametrize(
        "activity_type, error_type, message",
        [
            ("inject_fresh_tokens_on_resume", "SandboxNotRunningError", "Sandbox not in running state."),
            (
                "create_sandbox_for_repository",
                "ActiveSessionCapError",
                "You already have 10 cloud sandboxes running. Wait for one to finish or stop one, then try again.",
            ),
        ],
    )
    async def test_run_persists_activity_failure_cause_not_the_wrapper(
        self, monkeypatch, activity_type: str, error_type: str, message: str
    ):
        workflow = ProcessTaskWorkflow()
        error = ActivityError(
            "Activity task failed",
            scheduled_event_id=10,
            started_event_id=11,
            identity="worker-1",
            activity_type=activity_type,
            activity_id="activity-1",
            retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
        )
        error.__cause__ = ApplicationError(message, type=error_type)
        update_task_run_status_mock = AsyncMock()

        monkeypatch.setattr(
            workflow, "_get_task_processing_context", AsyncMock(return_value=_build_context(github_integration_id=123))
        )
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_get_sandbox_for_repository", AsyncMock(side_effect=error))

        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is False
        assert result.error == message
        update_task_run_status_mock.assert_awaited_with(
            "failed",
            error_message=message,
            run_id="run-id",
            error_type=error_type,
            failed_activity_type=activity_type,
            failed_activity_retry_state="MAXIMUM_ATTEMPTS_REACHED",
        )

    async def test_run_skips_relay_when_sandbox_event_ingest_is_enabled(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        context = _build_context(github_integration_id=123, sandbox_event_ingest_enabled=True)
        get_task_processing_context_mock = AsyncMock(return_value=context)
        update_task_run_status_mock = AsyncMock()
        track_workflow_event_mock = AsyncMock()
        post_slack_update_mock = AsyncMock()
        read_sandbox_logs_mock = AsyncMock()
        cleanup_sandbox_mock = AsyncMock()
        create_resume_snapshot_mock = AsyncMock()
        relay_sandbox_events_mock = AsyncMock()

        monkeypatch.setattr(workflow, "_get_task_processing_context", get_task_processing_context_mock)
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", track_workflow_event_mock)
        monkeypatch.setattr(workflow, "_post_slack_update", post_slack_update_mock)
        monkeypatch.setattr(workflow, "_read_sandbox_logs", read_sandbox_logs_mock)
        monkeypatch.setattr(workflow, "_cleanup_sandbox", cleanup_sandbox_mock)
        monkeypatch.setattr(workflow, "_create_resume_snapshot", create_resume_snapshot_mock)
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(
            workflow,
            "_get_sandbox_for_repository",
            AsyncMock(
                return_value=GetSandboxForRepositoryOutput(
                    sandbox_id="sandbox-123",
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                    used_snapshot=False,
                    should_create_snapshot=False,
                )
            ),
        )
        monkeypatch.setattr(
            workflow,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                )
            ),
        )
        monkeypatch.setattr(
            workflow, "_wait_for_event", AsyncMock(return_value=process_task_workflow_module.TaskEvent.TIMEOUT_REACHED)
        )
        monkeypatch.setattr(workflow, "_relay_sandbox_events", relay_sandbox_events_mock)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))

        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is True
        relay_sandbox_events_mock.assert_not_awaited()

    @pytest.mark.parametrize("background_slack_and_track", [True, False])
    async def test_run_relays_agent_design_signals_when_ingest_and_agent_design_enabled(
        self, background_slack_and_track, monkeypatch
    ):
        workflow = ProcessTaskWorkflow()
        context = _build_context(github_integration_id=123, sandbox_event_ingest_enabled=True)
        relay_sandbox_events_mock = AsyncMock()
        relay_agent_design_signals_mock = AsyncMock()

        monkeypatch.setattr(workflow, "_get_task_processing_context", AsyncMock(return_value=context))
        monkeypatch.setattr(workflow, "_update_task_run_status", AsyncMock())
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow, "_read_sandbox_logs", AsyncMock())
        monkeypatch.setattr(workflow, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(workflow, "_create_resume_snapshot", AsyncMock())
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(workflow, "_resolve_agent_design_flag", AsyncMock(return_value=True))
        monkeypatch.setattr(
            workflow,
            "_get_sandbox_for_repository",
            AsyncMock(
                return_value=GetSandboxForRepositoryOutput(
                    sandbox_id="sandbox-123",
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                    used_snapshot=False,
                    should_create_snapshot=False,
                )
            ),
        )
        monkeypatch.setattr(
            workflow,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                )
            ),
        )
        monkeypatch.setattr(
            workflow, "_wait_for_event", AsyncMock(return_value=process_task_workflow_module.TaskEvent.TIMEOUT_REACHED)
        )
        monkeypatch.setattr(workflow, "_relay_sandbox_events", relay_sandbox_events_mock)
        monkeypatch.setattr(workflow, "_relay_agent_design_signals", relay_agent_design_signals_mock)
        start_slack_relay_mock = AsyncMock()
        monkeypatch.setattr(workflow, "_start_slack_agent_design_relay", start_slack_relay_mock)
        monkeypatch.setattr(
            process_task_workflow_module.workflow,
            "patched",
            Mock(
                side_effect=lambda patch_id: (
                    background_slack_and_track
                    or patch_id != process_task_workflow_module._PATCH_ID_BACKGROUND_SLACK_AND_TRACK
                )
            ),
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))

        result = await workflow.run(
            ProcessTaskInput(
                run_id="run-id", slack_thread_context={"channel": "C1", "person_message": "Why is the export slow?"}
            )
        )

        assert result.success is True
        relay_sandbox_events_mock.assert_not_called()
        relay_agent_design_signals_mock.assert_called_once()
        # The plan shows while the sandbox provisions, so the relay starts before the first turn. The
        # mention goes with it alone, not with the context every later payload carries.
        start_slack_relay_mock.assert_awaited_once_with(
            {"channel": "C1"}, setup_title="Setting up sandbox", person_message="Why is the export slow?"
        )

    @pytest.mark.parametrize(
        "early_relay_open, expected_starts",
        [(True, []), (False, [call({"channel": "C1"}, message_id="msg-2")])],
    )
    async def test_turn_started_reuses_the_relay_started_during_provisioning(self, early_relay_open, expected_starts):
        # A second relay for the first turn would post a second reply in the thread.
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        workflow._is_agent_design_enabled = True
        workflow._early_slack_relay_open = early_relay_open
        start_relay_mock = AsyncMock()
        workflow._start_slack_agent_design_relay = start_relay_mock  # type: ignore[method-assign]

        await workflow.turn_started({"slack_thread_context": {"channel": "C1"}, "message_id": "msg-2"})

        assert start_relay_mock.call_args_list == expected_starts
        assert workflow._early_slack_relay_open is False

    @pytest.mark.parametrize(
        "relay_open, step, forwarded",
        [
            (True, "clone", True),
            # Pull request and CI steps come after the agent starts, and its own lines cover them.
            (True, "pr", False),
            # A follow-up turn reuses the running sandbox, so no setup shows in its plan.
            (False, "clone", False),
        ],
    )
    async def test_emit_progress_shows_sandbox_setup_in_the_early_slack_plan(
        self, monkeypatch, relay_open, step, forwarded
    ):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        workflow._early_slack_relay_open = relay_open
        monkeypatch.setattr(workflow, "_run_progress_activity", AsyncMock(return_value=True))
        forward_mock = Mock()
        monkeypatch.setattr(workflow, "_forward_slack_setup_step", forward_mock)

        await workflow._emit_progress(step, "in_progress", "Cloning repository", "setup")

        assert forward_mock.called is forwarded

    @pytest.mark.parametrize(
        "origin_product, billing_product, pr_progress_emitted, ci_repetitions, end_of_turn_received, expected_status, spend_fails, cleanup_fails",
        [
            (None, None, False, 1, None, "completed", False, False),
            (None, None, False, 1, True, "completed", False, False),
            # The agent was mid-turn when the sandbox vanished, so the workflow step waiting on
            # this run has no work to continue from.
            ("workflow", None, False, 1, False, "failed", False, False),
            # Every other origin keeps completing: the run is the snapshot its reader or its resume
            # flow picks up, and a red run in the task list would report breakage that never was.
            (None, None, False, 1, False, "completed", False, False),
            ("slack", None, False, 1, False, "completed", False, False),
            ("user_created", None, False, 1, None, "completed", False, False),
            ("signal_report", None, False, 1, None, "completed", False, False),
            ("signal_report", "posthog_ai", False, 1, None, "completed", False, False),
            ("signals_scout", None, False, 1, None, "completed", False, False),
            ("signal_report", None, False, 1, None, "completed", True, False),
            ("signals_scout", None, False, 1, None, "completed", True, False),
            ("signals_scout", None, False, 1, None, "completed", False, True),
            # Onboarding runs are one-shot, so a vanished sandbox is a failed setup rather than a
            # resumable snapshot.
            ("onboarding", None, False, 1, None, "failed", False, False),
            # Unless the PR is already open: the wizard reads the terminal status, so a downgrade
            # would report a failed install over a PR the user can merge.
            ("onboarding", None, True, 1, None, "completed", False, False),
            # No follow-up round ever ran, so the empty PR latch is unobserved rather than evidence
            # of no PR. Downgrading here would fail a run whose PR the loop never got to look at.
            ("onboarding", None, False, 0, None, "completed", False, False),
        ],
    )
    async def test_run_completes_when_credential_refresh_detects_sandbox_gone(
        self,
        monkeypatch,
        origin_product,
        billing_product,
        pr_progress_emitted,
        ci_repetitions,
        end_of_turn_received,
        expected_status,
        spend_fails,
        cleanup_fails,
        caplog,
    ):
        workflow = ProcessTaskWorkflow()
        workflow._pr_progress_emitted = pr_progress_emitted
        workflow._ci_repetitions = ci_repetitions
        context = dataclasses.replace(
            _build_context(github_integration_id=123, origin_product=origin_product),
            state={"billing_product": billing_product} if billing_product else {},
        )
        update_task_run_status_mock = AsyncMock()
        cleanup_sandbox_mock = AsyncMock(side_effect=RuntimeError("cleanup failed") if cleanup_fails else None)

        monkeypatch.setattr(workflow, "_get_task_processing_context", AsyncMock(return_value=context))
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow, "_read_sandbox_logs", AsyncMock())
        monkeypatch.setattr(workflow, "_cleanup_sandbox", cleanup_sandbox_mock)
        monkeypatch.setattr(workflow, "_create_resume_snapshot", AsyncMock())
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(
            workflow,
            "_get_sandbox_for_repository",
            AsyncMock(
                return_value=GetSandboxForRepositoryOutput(
                    sandbox_id="sandbox-123",
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                    used_snapshot=False,
                    should_create_snapshot=False,
                )
            ),
        )
        monkeypatch.setattr(
            workflow,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                )
            ),
        )
        monkeypatch.setattr(workflow, "_relay_sandbox_events", AsyncMock())
        monkeypatch.setattr(workflow, "_run_credential_refresh_until_sandbox_gone", AsyncMock())

        # Boot opens the turn, so the parametrized flag state is applied at wait time.
        async def wait_for_event():
            workflow._end_of_turn_received = end_of_turn_received
            return process_task_workflow_module.TaskEvent.SANDBOX_GONE

        monkeypatch.setattr(workflow, "_wait_for_event", wait_for_event)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))

        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", logging.getLogger("temporalio.workflow"))

        async def finish_spend(activity_fn, run_id, **kwargs):
            assert activity_fn is process_task_workflow_module.complete_signal_spend
            assert run_id == "run-id"
            cleanup_sandbox_mock.assert_awaited_once()
            if spend_fails:
                raise ActivityError(
                    "Task usage is not settled",
                    scheduled_event_id=1,
                    started_event_id=2,
                    identity="test",
                    activity_type="complete_signal_spend",
                    activity_id="billing",
                    retry_state=RetryState.TIMEOUT,
                )

        finish_spend_mock = AsyncMock(side_effect=finish_spend)
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", finish_spend_mock)
        if cleanup_fails:
            with pytest.raises(RuntimeError, match="cleanup failed"):
                await workflow.run(ProcessTaskInput(run_id="run-id"))
            finish_spend_mock.assert_awaited_once()
            return
        result = await workflow.run(ProcessTaskInput(run_id="run-id"))
        assert finish_spend_mock.await_count == (
            1 if origin_product in {"signal_report", "signals_scout"} and billing_product != "posthog_ai" else 0
        )

        assert result.success is True
        if spend_fails:
            assert "signals.spend.accounting_failed" in caplog.text
        assert workflow._completion_status == expected_status
        update_task_run_status_mock.assert_any_await(
            expected_status,
            error_message=SANDBOX_GONE_ERROR_MESSAGE,
            error_type=None,
            timeout_marker=SANDBOX_GONE_STATE_KEY,
            failed_activity_type=None,
            failed_activity_retry_state=None,
        )
        cleanup_sandbox_mock.assert_awaited_once_with("sandbox-123", complete_stream=True)

    @pytest.mark.parametrize(
        "limit_patch_recorded, expected_kwargs",
        [
            pytest.param(
                True,
                {
                    "error_message": SANDBOX_GONE_ERROR_MESSAGE,
                    "error_type": None,
                    "timeout_marker": SANDBOX_GONE_STATE_KEY,
                    "failed_activity_type": None,
                    "failed_activity_retry_state": None,
                },
                id="ends_the_run",
            ),
            pytest.param(False, {"timed_out_inactivity": True}, id="history_without_the_patch_keeps_waiting"),
        ],
    )
    async def test_an_idle_run_ends_when_rotation_fails_at_the_sandbox_limit(
        self, monkeypatch, limit_patch_recorded, expected_kwargs
    ):
        now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
        time_to_limit = timedelta(minutes=7)
        workflow = ProcessTaskWorkflow()
        context = _build_context(github_integration_id=123, state={"mode": "interactive"}, create_pr=False)
        context.sandbox_rotation_enabled = True
        update_task_run_status_mock = AsyncMock()
        live_sandbox = GetSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
            used_snapshot=False,
            should_create_snapshot=False,
        )

        monkeypatch.setattr(workflow, "_get_task_processing_context", AsyncMock(return_value=context))
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow, "_read_sandbox_logs", AsyncMock())
        monkeypatch.setattr(workflow, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(
            workflow,
            "_get_sandbox_for_repository",
            AsyncMock(side_effect=[live_sandbox, RuntimeError("replacement sandbox failed to boot")]),
        )
        monkeypatch.setattr(
            workflow,
            "_create_resume_snapshot_output",
            AsyncMock(return_value=CreateResumeSnapshotOutput(external_id="snap-1", snapshot_mount_path="/mnt/work")),
        )
        monkeypatch.setattr(
            workflow,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example", connect_token="connect-token"
                )
            ),
        )
        monkeypatch.setattr(workflow, "_relay_sandbox_events", AsyncMock())
        monkeypatch.setattr(workflow, "_run_credential_refresh_until_sandbox_gone", AsyncMock())

        wait_for_next_event = workflow._wait_for_event
        deadline_reached = False

        async def wait_for_event():
            nonlocal deadline_reached
            if deadline_reached:
                return await wait_for_next_event()
            deadline_reached = True
            workflow._agent_active = False
            workflow._end_of_turn_received = True
            workflow._sandbox_rotation_idle = True
            workflow._sandbox_ttl_expires_at = now + time_to_limit
            return process_task_workflow_module.TaskEvent.SANDBOX_TTL_APPROACHING

        async def fake_wait_condition(condition):
            while not condition():
                await asyncio.sleep(0)

        async def only_the_inactivity_timer_elapses(seconds):
            if seconds == time_to_limit.total_seconds():
                await asyncio.Event().wait()

        monkeypatch.setattr(workflow, "_wait_for_event", wait_for_event)
        monkeypatch.setattr(
            process_task_workflow_module.workflow,
            "patched",
            Mock(
                side_effect=lambda patch_id: (
                    limit_patch_recorded or patch_id != process_task_workflow_module._PATCH_ID_END_RUN_AT_SANDBOX_LIMIT
                )
            ),
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=now))
        monkeypatch.setattr(process_task_workflow_module.workflow, "sleep", only_the_inactivity_timer_elapses)
        monkeypatch.setattr(process_task_workflow_module.workflow, "wait", asyncio.wait)
        monkeypatch.setattr(process_task_workflow_module.workflow, "wait_condition", fake_wait_condition)
        monkeypatch.setattr(process_task_workflow_module.workflow, "set_current_details", Mock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", AsyncMock())

        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is True
        update_task_run_status_mock.assert_any_await("completed", **expected_kwargs)

    @pytest.mark.parametrize(
        "event, origin_product, pr_progress_emitted, ci_repetitions, end_of_turn_received, turn_succeeded, expected_status, expected_kwargs",
        [
            (
                process_task_workflow_module.TaskEvent.TIMEOUT_REACHED,
                None,
                False,
                1,
                None,
                False,
                "completed",
                {"timed_out_inactivity": True},
            ),
            (
                process_task_workflow_module.TaskEvent.TIMEOUT_REACHED,
                "onboarding",
                False,
                1,
                None,
                False,
                "failed",
                {"timed_out_inactivity": True},
            ),
            # An onboarding run that already opened its PR delivered its install; the CI
            # follow-up loop simply ran out, so the wizard must still read success.
            (
                process_task_workflow_module.TaskEvent.TIMEOUT_REACHED,
                "onboarding",
                True,
                1,
                None,
                False,
                "completed",
                {"timed_out_inactivity": True},
            ),
            # The follow-up loop never ran, so nothing ever checked for a PR. Without that
            # observation the empty latch proves nothing and the run keeps completing.
            (
                process_task_workflow_module.TaskEvent.TIMEOUT_REACHED,
                "onboarding",
                False,
                0,
                None,
                False,
                "completed",
                {"timed_out_inactivity": True},
            ),
            # The agent was still mid-turn when the timer fired, so the step waiting on this run
            # has to hear that its work never happened.
            (
                process_task_workflow_module.TaskEvent.TIMEOUT_REACHED,
                "workflow",
                False,
                1,
                False,
                False,
                "failed",
                {"error_message": AGENT_LOST_ERROR_MESSAGE, "timed_out_inactivity": True},
            ),
            # An attended run ends the same way every time it answers and then idles out, so the
            # open turn is its normal exit rather than a lost agent.
            (
                process_task_workflow_module.TaskEvent.TIMEOUT_REACHED,
                "slack",
                False,
                1,
                False,
                False,
                "completed",
                {"timed_out_inactivity": True},
            ),
            (
                process_task_workflow_module.TaskEvent.MAX_DURATION_REACHED,
                None,
                False,
                1,
                None,
                False,
                "failed",
                {"timeout_marker": TIMED_OUT_WALL_CLOCK_STATE_KEY},
            ),
            (
                process_task_workflow_module.TaskEvent.MAX_DURATION_REACHED,
                "onboarding",
                False,
                1,
                None,
                False,
                "failed",
                {"timeout_marker": TIMED_OUT_WALL_CLOCK_STATE_KEY},
            ),
            (
                process_task_workflow_module.TaskEvent.MAX_DURATION_REACHED,
                "signal_report",
                True,
                1,
                True,
                True,
                "completed",
                {"timeout_marker": TIMED_OUT_WALL_CLOCK_STATE_KEY},
            ),
            (
                process_task_workflow_module.TaskEvent.MAX_DURATION_REACHED,
                "signal_report",
                False,
                1,
                True,
                True,
                "failed",
                {"timeout_marker": TIMED_OUT_WALL_CLOCK_STATE_KEY},
            ),
            (
                process_task_workflow_module.TaskEvent.MAX_DURATION_REACHED,
                "signal_report",
                True,
                1,
                True,
                False,
                "failed",
                {"timeout_marker": TIMED_OUT_WALL_CLOCK_STATE_KEY},
            ),
        ],
    )
    async def test_run_terminalizes_timeouts_with_their_marker(
        self,
        monkeypatch,
        event,
        origin_product,
        pr_progress_emitted,
        ci_repetitions,
        end_of_turn_received,
        turn_succeeded,
        expected_status,
        expected_kwargs,
    ):
        # A report implementation that delivered a PR and finished its turn can complete when its
        # watcher reaches the wall-clock cap. Other wall-clock exits still fail.
        workflow = ProcessTaskWorkflow()
        workflow._pr_progress_emitted = pr_progress_emitted
        workflow._ci_repetitions = ci_repetitions
        context = _build_context(github_integration_id=123, origin_product=origin_product)
        update_task_run_status_mock = AsyncMock()

        monkeypatch.setattr(workflow, "_get_task_processing_context", AsyncMock(return_value=context))
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow, "_read_sandbox_logs", AsyncMock())
        monkeypatch.setattr(workflow, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(workflow, "_create_resume_snapshot", AsyncMock())
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(
            workflow,
            "_get_sandbox_for_repository",
            AsyncMock(
                return_value=GetSandboxForRepositoryOutput(
                    sandbox_id="sandbox-123",
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                    used_snapshot=False,
                    should_create_snapshot=False,
                )
            ),
        )
        monkeypatch.setattr(
            workflow,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                )
            ),
        )
        monkeypatch.setattr(workflow, "_relay_sandbox_events", AsyncMock())

        async def wait_for_event():
            workflow._end_of_turn_received = end_of_turn_received
            workflow._agent_active = False if end_of_turn_received is True else None
            workflow._last_turn_succeeded = turn_succeeded
            return event

        monkeypatch.setattr(workflow, "_wait_for_event", wait_for_event)
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        # workflow.logger resolves the replay flag off the workflow event loop, which this
        # loop-free unit test doesn't have.
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        finish_spend = AsyncMock()
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", finish_spend)
        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is True
        update_task_run_status_mock.assert_any_await(expected_status, **expected_kwargs)
        assert finish_spend.await_count == (1 if origin_product == "signal_report" else 0)

    @pytest.mark.parametrize(
        "create_pr, pr_progress_emitted, ci_repetitions, expected",
        [
            # The follow-up loop looked and found no PR, so the run provably delivered nothing.
            (True, False, 1, True),
            # The loop looked and found one: the install landed.
            (True, True, 1, False),
            # The loop never ran (disabled for the org, or the exit landed inside the first
            # follow-up delay), so the empty latch is an absence of observation, not of a PR.
            (True, False, 0, False),
            # No PR was ever expected, so there is nothing to observe and nothing was delivered.
            (False, False, 0, True),
        ],
    )
    def test_onboarding_exit_is_failure_requires_an_observed_pr_absence(
        self, monkeypatch, create_pr, pr_progress_emitted, ci_repetitions, expected
    ):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, origin_product="onboarding", create_pr=create_pr)
        workflow._pr_progress_emitted = pr_progress_emitted
        workflow._ci_repetitions = ci_repetitions

        assert workflow._onboarding_exit_is_failure() is expected

    async def test_run_skips_slack_post_after_provisioning(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        post_slack_update_mock = AsyncMock()

        monkeypatch.setattr(
            workflow, "_get_task_processing_context", AsyncMock(return_value=_build_context(github_integration_id=123))
        )
        monkeypatch.setattr(workflow, "_update_task_run_status", AsyncMock())
        monkeypatch.setattr(workflow, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow, "_post_slack_update", post_slack_update_mock)
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())
        monkeypatch.setattr(workflow, "_read_sandbox_logs", AsyncMock())
        monkeypatch.setattr(workflow, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(workflow, "_create_resume_snapshot", AsyncMock())
        monkeypatch.setattr(workflow, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(
            workflow,
            "_get_sandbox_for_repository",
            AsyncMock(
                return_value=GetSandboxForRepositoryOutput(
                    sandbox_id="sandbox-123",
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                    used_snapshot=False,
                    should_create_snapshot=False,
                )
            ),
        )
        monkeypatch.setattr(
            workflow,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                )
            ),
        )
        monkeypatch.setattr(
            workflow, "_wait_for_event", AsyncMock(return_value=process_task_workflow_module.TaskEvent.TIMEOUT_REACHED)
        )
        monkeypatch.setattr(workflow, "_relay_sandbox_events", AsyncMock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))

        result = await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert result.success is True
        assert post_slack_update_mock.await_count == 2

    async def test_run_drains_boot_progress_cards_still_pending_at_exit(self, monkeypatch):
        workflow_instance = ProcessTaskWorkflow()
        release = asyncio.Event()
        started: list[tuple[str, str]] = []
        emitted: list[tuple[str, str]] = []

        async def blocked_emit(activity_input: EmitProgressInput) -> None:
            started.append((activity_input.step, activity_input.status))
            await release.wait()
            emitted.append((activity_input.step, activity_input.status))

        def fake_execute_activity(activity_fn: Any, activity_input: Any, **kwargs: Any) -> Awaitable[None]:
            assert activity_fn is emit_progress_activity
            return blocked_emit(activity_input)

        monkeypatch.setattr(
            workflow_instance,
            "_get_task_processing_context",
            AsyncMock(return_value=_build_context(github_integration_id=123)),
        )
        monkeypatch.setattr(workflow_instance, "_update_task_run_status", AsyncMock())
        monkeypatch.setattr(workflow_instance, "_track_workflow_event", AsyncMock())
        monkeypatch.setattr(workflow_instance, "_post_slack_update", AsyncMock())
        monkeypatch.setattr(workflow_instance, "_read_sandbox_logs", AsyncMock())
        monkeypatch.setattr(workflow_instance, "_cleanup_sandbox", AsyncMock())
        monkeypatch.setattr(workflow_instance, "_create_resume_snapshot", AsyncMock())
        monkeypatch.setattr(workflow_instance, "_forward_pending_user_message", AsyncMock())
        monkeypatch.setattr(
            workflow_instance,
            "_get_sandbox_for_repository",
            AsyncMock(
                return_value=GetSandboxForRepositoryOutput(
                    sandbox_id="sandbox-123",
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                    used_snapshot=False,
                    should_create_snapshot=False,
                )
            ),
        )
        monkeypatch.setattr(
            workflow_instance,
            "_start_agent_server",
            AsyncMock(
                return_value=StartAgentServerOutput(
                    sandbox_url="https://sandbox.example",
                    connect_token="connect-token",
                )
            ),
        )
        monkeypatch.setattr(
            workflow_instance,
            "_wait_for_event",
            AsyncMock(return_value=process_task_workflow_module.TaskEvent.TIMEOUT_REACHED),
        )
        monkeypatch.setattr(workflow_instance, "_relay_sandbox_events", AsyncMock())
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        run_task = asyncio.create_task(workflow_instance.run(ProcessTaskInput(run_id="run-id")))
        done, _ = await asyncio.wait([run_task], timeout=0.2)
        assert not done, "run() finished while a boot progress card was still pending"
        assert started == [("sandbox", "in_progress")]

        release.set()
        result = await asyncio.wait_for(run_task, timeout=5)

        assert result.success is True
        assert emitted == [("sandbox", "in_progress"), ("agent", "in_progress"), ("agent", "completed")]
        assert workflow_instance._pending_progress_activities == {}

    async def test_get_sandbox_for_repository_skips_clone_and_checkout_for_private_repo_without_github_integration(
        self, monkeypatch
    ):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=None)

        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/charts",
            github_token="",
            branch="feature-branch",
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=True,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="published sandbox base image",
            sandbox_creation_timeout_seconds=30 * 60,
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        activity_calls: list[object] = []
        create_activity_kwargs: dict[str, Any] = {}

        async def fake_execute_activity(activity_fn, *args, **kwargs):
            activity_calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                create_activity_kwargs.update(kwargs)
                return created
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        result = await workflow._get_sandbox_for_repository()

        assert result.sandbox_id == "sandbox-123"
        assert workflow._sandbox_id_for_cleanup == "sandbox-123"
        assert create_activity_kwargs["start_to_close_timeout"] == timedelta(minutes=30)
        assert clone_repository_in_sandbox not in activity_calls
        assert checkout_branch_in_sandbox not in activity_calls

    async def test_sandbox_creation_stops_when_task_completes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        process_workflow = ProcessTaskWorkflow()
        process_workflow._context = _build_context(github_integration_id=None)
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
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
            sandbox_creation_timeout_seconds=30 * 60,
            sandbox_creation_cancellable=True,
        )
        creation_cancelled = asyncio.Event()
        start_activity_kwargs: dict[str, Any] = {}

        async def blocked_creation() -> CreateSandboxForRepositoryOutput:
            try:
                await asyncio.Event().wait()
                raise AssertionError("sandbox creation unexpectedly completed")
            finally:
                creation_cancelled.set()

        def fake_start_activity(*args: Any, **kwargs: Any) -> asyncio.Task[CreateSandboxForRepositoryOutput]:
            start_activity_kwargs.update(kwargs)
            return asyncio.create_task(blocked_creation())

        async def fake_wait_condition(predicate: Callable[[], bool]) -> None:
            process_workflow._task_completed = True
            assert predicate()

        monkeypatch.setattr(process_task_workflow_module.workflow, "start_activity", fake_start_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "wait_condition", fake_wait_condition)

        with pytest.raises(process_task_workflow_module._TaskCompletedDuringSandboxCreation):
            await process_workflow._run_sandbox_creation_activity(prepared)

        assert creation_cancelled.is_set()
        assert start_activity_kwargs["start_to_close_timeout"] == timedelta(minutes=30)
        assert start_activity_kwargs["heartbeat_timeout"] == timedelta(seconds=30)
        assert (
            start_activity_kwargs["cancellation_type"]
            == process_task_workflow_module.workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED
        )

    async def test_get_sandbox_for_repository_injects_fresh_tokens_on_resume(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"snapshot_external_id": "im-abc123", "resume_from_run_id": "previous-run-id"},
        )

        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="ghs_fresh",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id="im-abc123",
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="resume_snapshot",
            image_source_label="resume snapshot im-abc123",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        activity_calls: list[object] = []
        inject_call_args: dict = {}

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            activity_calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is inject_fresh_tokens_on_resume:
                inject_call_args["input"] = args[0]
                return None
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        result = await workflow._get_sandbox_for_repository()

        assert result.sandbox_id == "sandbox-123"
        assert inject_fresh_tokens_on_resume in activity_calls
        # Should run after create, before any clone/checkout
        assert activity_calls.index(inject_fresh_tokens_on_resume) > activity_calls.index(create_sandbox_for_repository)
        assert clone_repository_in_sandbox not in activity_calls
        assert checkout_branch_in_sandbox not in activity_calls
        assert inject_call_args["input"].sandbox_id == "sandbox-123"
        assert inject_call_args["input"].repository == "posthog/posthog-js"

    @pytest.mark.parametrize(
        ("snapshot_external_id", "patched", "expected_checkouts"),
        [
            ("im-abc123", True, []),
            (None, True, [("feature-branch", True)]),
            (None, False, []),
        ],
        ids=["task_snapshot_restored", "task_snapshot_expired", "task_snapshot_expired_on_an_older_history"],
    )
    async def test_get_sandbox_for_repository_checks_out_the_branch_on_an_unrestored_resume(
        self, monkeypatch, snapshot_external_id, patched, expected_checkouts
    ):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"snapshot_external_id": "im-abc123", "resume_from_run_id": "previous-run-id"},
        )
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="ghs_fresh",
            branch="feature-branch",
            environment_variables={},
            snapshot_id=None if snapshot_external_id else "repo-snapshot-id",
            snapshot_external_id=snapshot_external_id,
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="resume_snapshot" if snapshot_external_id else "repository_snapshot",
            image_source_label="snapshot",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        checkouts: list[tuple[str, bool]] = []

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is checkout_branch_in_sandbox:
                checkouts.append((args[0].branch, args[0].used_snapshot))
            return None

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(
            process_task_workflow_module.workflow,
            "patched",
            lambda patch_id: (
                patched or patch_id != process_task_workflow_module._PATCH_ID_CHECKOUT_BRANCH_ON_UNRESTORED_RESUME
            ),
        )

        await workflow._get_sandbox_for_repository()

        assert checkouts == expected_checkouts

    async def test_get_sandbox_for_repository_skips_token_injection_when_not_resuming(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)

        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="ghs_fresh",
            branch=None,
            environment_variables={},
            snapshot_id="repo-snapshot-id",
            snapshot_external_id=None,
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="repository_snapshot",
            image_source_label="repository snapshot x",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        activity_calls: list[object] = []

        async def fake_execute_activity(activity_fn, *args, **kwargs):
            activity_calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        await workflow._get_sandbox_for_repository()

        assert inject_fresh_tokens_on_resume not in activity_calls

    async def test_get_sandbox_for_repository_clones_every_repository(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"repositories": ["posthog/posthog", "posthog/code"]},
            custom_image_name="posthog-dev-stack",
        )
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog",
            github_token="ghs_token",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=True,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="published sandbox base image",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        cloned: list[str] = []
        clone_options: dict[str, dict[str, Any]] = {}

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is clone_repository_in_sandbox:
                cloned.append(args[0].repository)
                clone_options[args[0].repository] = kwargs
                return None
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        result = await workflow._get_sandbox_for_repository()

        assert cloned == ["posthog/posthog", "posthog/code"]
        for repository in ("posthog/posthog", "posthog/code"):
            assert clone_options[repository]["start_to_close_timeout"] == timedelta(minutes=5)
            assert clone_options[repository]["schedule_to_close_timeout"] == timedelta(minutes=5)
            assert clone_options[repository]["retry_policy"].maximum_attempts == 6
        assert result.clone_ms is None

    @pytest.mark.parametrize(
        "git_egress, expected_peak",
        [(True, process_task_workflow_module.GIT_EGRESS_CLONE_CONCURRENCY), (False, 5)],
        ids=["git_egress", "direct"],
    )
    async def test_initial_clone_concurrency_matches_the_egress_transfer_cap(
        self, monkeypatch, git_egress: bool, expected_peak: int
    ) -> None:
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=None if git_egress else 123,
            state={"repositories": [f"posthog/repo{index}" for index in range(5)]},
        )
        if git_egress:
            workflow._context.agent_egress_git_reads = True
            workflow._git_egress_supported = True
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/repo0",
            github_token="",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=True,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="published sandbox base image",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        active = 0
        peak = 0

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal active, peak
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is await_agent_egress_git:
                return None
            if activity_fn is emit_progress_activity:
                return None
            if activity_fn is clone_repository_in_sandbox:
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0)
                active -= 1
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(workflow, "_observe_egress", AsyncMock())

        await workflow._get_sandbox_for_repository()

        assert peak == expected_peak

    async def test_overlap_releases_agent_after_primary_clone_and_materializes_failed_secondary(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"repositories": ["posthog/posthog", "posthog/code"]},
        )
        workflow._context.overlap_clone_boot_enabled = True
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog",
            github_token="ghs_token",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=True,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="published sandbox base image",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        secondary_clone_started = asyncio.Event()
        release_secondary_clone = asyncio.Event()
        ready_inputs: list[Any] = []

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is launch_agent_server:
                return StartAgentServerOutput(sandbox_url=created.sandbox_url)
            if activity_fn is clone_repository_in_sandbox:
                if args[0].repository == "posthog/code":
                    secondary_clone_started.set()
                    await release_secondary_clone.wait()
                    raise RuntimeError("secondary clone failed")
                else:
                    await secondary_clone_started.wait()
                return None
            if activity_fn is mark_repo_ready:
                ready_inputs.append(args[0])
                if args[0].release_barrier:
                    assert secondary_clone_started.is_set()
                    assert not release_secondary_clone.is_set()
                    release_secondary_clone.set()
                else:
                    assert release_secondary_clone.is_set()
                return None
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        result = await workflow._get_sandbox_for_repository()

        assert result.agent_server_launched is True
        assert release_secondary_clone.is_set()
        assert len(ready_inputs) == 2
        assert ready_inputs[0].failed_repositories is None
        assert ready_inputs[0].release_barrier is True
        assert ready_inputs[1].failed_repositories == ["posthog/code"]
        assert ready_inputs[1].release_barrier is False

    @pytest.mark.parametrize("fail_on_primary_clone_failure", [True, False])
    @pytest.mark.parametrize("clone_times_out", [True, False])
    async def test_overlap_primary_clone_failure(
        self, monkeypatch: pytest.MonkeyPatch, fail_on_primary_clone_failure: bool, clone_times_out: bool
    ) -> None:
        clone_error: Exception = RuntimeError("clone timed out")
        if clone_times_out:
            clone_error = ActivityError(
                "clone timed out",
                scheduled_event_id=1,
                started_event_id=2,
                identity="test-worker",
                activity_type="clone_repository_in_sandbox",
                activity_id="clone",
                retry_state=RetryState.TIMEOUT,
            )
            clone_error.__cause__ = ActivityTimeoutError(
                "clone deadline exceeded", type=TimeoutType.SCHEDULE_TO_CLOSE, last_heartbeat_details=[]
            )
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"repositories": ["posthog/posthog"]},
        )
        workflow._context.overlap_clone_boot_enabled = True
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog",
            github_token="ghs_token",
            branch="feature-branch",
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=True,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="published sandbox base image",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        calls: list[object] = []
        progress: list[Any] = []
        ready_inputs: list[Any] = []

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is launch_agent_server:
                return StartAgentServerOutput(sandbox_url=created.sandbox_url)
            if activity_fn is clone_repository_in_sandbox:
                assert kwargs["retry_policy"].maximum_attempts == 6
                raise clone_error
            if activity_fn is mark_repo_ready:
                ready_inputs.append(args[0])
                return None
            if activity_fn is emit_progress_activity:
                progress.append(args[0])
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(
            process_task_workflow_module.workflow,
            "patched",
            lambda patch_id: (
                fail_on_primary_clone_failure
                or patch_id != process_task_workflow_module._PATCH_ID_FAIL_RUN_ON_PRIMARY_CLONE_FAILURE
            ),
        )
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        if fail_on_primary_clone_failure:
            with pytest.raises(type(clone_error), match="clone timed out"):
                await workflow._get_sandbox_for_repository()
            assert mark_repo_ready not in calls
            assert checkout_branch_in_sandbox not in calls
            return

        result = await workflow._get_sandbox_for_repository()
        await workflow._flush_pending_progress_activities()

        assert result.agent_server_launched is True
        assert mark_repo_ready in calls
        assert checkout_branch_in_sandbox not in calls
        assert len(ready_inputs) == 1
        assert ready_inputs[0].failed_repositories == ["posthog/posthog"]
        assert ready_inputs[0].release_barrier is True
        assert progress[-1].label == "Repository clone failed; continuing without it"
        assert progress[-1].detail == "Could not clone: posthog/posthog"

    async def test_clone_failure_does_not_hide_dead_sandbox_failure(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123)
        workflow._context.overlap_clone_boot_enabled = True
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog",
            github_token="ghs_token",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=None,
            used_snapshot=False,
            should_create_snapshot=True,
            shallow_clone=True,
            image_source="base_image",
            image_source_label="published sandbox base image",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        calls: list[object] = []

        async def fake_execute_activity(activity_fn: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is launch_agent_server:
                return StartAgentServerOutput(sandbox_url=created.sandbox_url)
            if activity_fn is clone_repository_in_sandbox:
                raise ApplicationError("sandbox disappeared", type="SandboxNotFoundError")
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        with pytest.raises(ApplicationError, match="sandbox disappeared"):
            await workflow._get_sandbox_for_repository()

        assert mark_repo_ready not in calls

    @pytest.mark.parametrize(
        "custom_image_name, expected_image_source, expected_image_source_label, resume_error_type",
        [
            (None, "base_image", "published sandbox base image", "SandboxNotRunningError"),
            (
                "sandbox-custom-abc",
                "custom_image",
                "custom base image sandbox-custom-abc",
                "ResumeSnapshotCredentialScrubError",
            ),
        ],
    )
    async def test_get_sandbox_for_repository_falls_back_to_fresh_sandbox_when_resume_injection_fails(
        self, monkeypatch, custom_image_name, expected_image_source, expected_image_source_label, resume_error_type
    ):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"snapshot_external_id": "im-abc123", "resume_from_run_id": "previous-run-id"},
            use_modal_vm_sandbox=custom_image_name is not None,
            custom_image_name=custom_image_name,
        )

        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="ghs_fresh",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id="im-abc123",
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="resume_snapshot",
            image_source_label="resume snapshot im-abc123",
        )
        created_dead = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-dead",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        created_fresh = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-fresh",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        activity_calls: list[object] = []
        create_inputs: list[CreateSandboxForRepositoryInput] = []
        invalidate_inputs: list[InvalidateResumeSnapshotInput] = []
        cleanup_inputs: list[CleanupSandboxInput] = []

        async def fake_execute_activity(activity_fn, *args, **kwargs):
            activity_calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                create_inputs.append(args[0])
                return created_dead if len(create_inputs) == 1 else created_fresh
            if activity_fn is inject_fresh_tokens_on_resume:
                raise ApplicationError("Resume could not safely reuse the sandbox.", type=resume_error_type)
            if activity_fn is invalidate_resume_snapshot:
                invalidate_inputs.append(args[0])
                return None
            if activity_fn is cleanup_sandbox:
                cleanup_inputs.append(args[0])
                return None
            if activity_fn in (clone_repository_in_sandbox, emit_progress_activity):
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())

        result = await workflow._get_sandbox_for_repository()

        assert result.sandbox_id == "sandbox-fresh"
        assert result.used_snapshot is False
        assert [i.run_id for i in invalidate_inputs] == ["run-id"]
        assert [i.sandbox_id for i in cleanup_inputs] == ["sandbox-dead"]
        assert len(create_inputs) == 2
        fresh_prepared = create_inputs[1].prepared
        assert fresh_prepared.snapshot_external_id is None
        assert fresh_prepared.used_snapshot is False
        assert fresh_prepared.should_create_snapshot is True
        assert fresh_prepared.image_source == expected_image_source
        assert fresh_prepared.image_source_label == expected_image_source_label
        assert clone_repository_in_sandbox in activity_calls

    async def test_get_sandbox_for_repository_propagates_non_dead_sandbox_failures(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"snapshot_external_id": "im-abc123", "resume_from_run_id": "previous-run-id"},
        )

        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="ghs_fresh",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id="im-abc123",
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="resume_snapshot",
            image_source_label="resume snapshot im-abc123",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-live",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
        )
        activity_calls: list[object] = []

        async def fake_execute_activity(activity_fn, *args, **kwargs):
            activity_calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is inject_fresh_tokens_on_resume:
                raise ApplicationError("Failed to refresh GitHub token", type="GitHubAuthenticationError")
            if activity_fn is emit_progress_activity:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        with pytest.raises(ApplicationError, match="Failed to refresh GitHub token"):
            await workflow._get_sandbox_for_repository()

        assert invalidate_resume_snapshot not in activity_calls
        assert cleanup_sandbox not in activity_calls

    @pytest.mark.parametrize(
        "mode, use_modal_resume_snapshots, expect_resume_snapshot_call",
        [
            ("interactive", True, True),
            ("interactive", False, False),
            ("background", True, False),
        ],
    )
    async def test_finally_block_creates_resume_snapshot_for_interactive_runs(
        self, monkeypatch, mode, use_modal_resume_snapshots, expect_resume_snapshot_call
    ):
        workflow = ProcessTaskWorkflow()
        get_task_processing_context_mock = AsyncMock(
            return_value=_build_context(
                github_integration_id=123,
                state={"mode": mode},
                use_modal_resume_snapshots=use_modal_resume_snapshots,
            )
        )
        update_task_run_status_mock = AsyncMock()
        track_workflow_event_mock = AsyncMock()
        post_slack_update_mock = AsyncMock()
        read_sandbox_logs_mock = AsyncMock()
        cleanup_sandbox_mock = AsyncMock()
        create_resume_snapshot_mock = AsyncMock()

        monkeypatch.setattr(workflow, "_get_task_processing_context", get_task_processing_context_mock)
        monkeypatch.setattr(workflow, "_update_task_run_status", update_task_run_status_mock)
        monkeypatch.setattr(workflow, "_track_workflow_event", track_workflow_event_mock)
        monkeypatch.setattr(workflow, "_post_slack_update", post_slack_update_mock)
        monkeypatch.setattr(workflow, "_read_sandbox_logs", read_sandbox_logs_mock)
        monkeypatch.setattr(workflow, "_cleanup_sandbox", cleanup_sandbox_mock)
        monkeypatch.setattr(workflow, "_create_resume_snapshot", create_resume_snapshot_mock)
        monkeypatch.setattr(workflow, "_emit_progress", AsyncMock())

        # Force the workflow into the finally block with a sandbox to clean up.
        async def fail_after_sandbox_creation() -> GetSandboxForRepositoryOutput:
            workflow._sandbox_id_for_cleanup = "sandbox-123"
            raise RuntimeError("forced failure to reach finally block")

        monkeypatch.setattr(workflow, "_get_sandbox_for_repository", fail_after_sandbox_creation)

        await workflow.run(ProcessTaskInput(run_id="run-id"))

        cleanup_sandbox_mock.assert_awaited_once_with("sandbox-123", complete_stream=True)
        if expect_resume_snapshot_call:
            create_resume_snapshot_mock.assert_awaited_once_with("sandbox-123", reason="teardown", allow_pruning=True)
        else:
            create_resume_snapshot_mock.assert_not_awaited()

    @pytest.mark.parametrize(
        "mode, flag_enabled, created_by_id, expected_calls",
        [
            (
                "interactive",
                True,
                42,
                [("persist", "sandbox-123", "teardown"), ("snapshot", "sandbox-123", "teardown")],
            ),
            ("interactive", False, 42, [("snapshot", "sandbox-123", "teardown")]),
            ("interactive", True, None, [("snapshot", "sandbox-123", "teardown")]),
            ("background", True, 42, []),
        ],
    )
    async def test_teardown_persists_agent_memory_before_the_resume_snapshot(
        self, monkeypatch, mode, flag_enabled, created_by_id, expected_calls
    ):
        workflow = ProcessTaskWorkflow()
        context = _build_context(github_integration_id=123, state={"mode": mode})
        context.persist_agent_memory_enabled = flag_enabled
        context.task_created_by_id = created_by_id
        calls: list[tuple[str, str, str]] = []

        async def record_persist(sandbox_id: str, *, reason: str) -> None:
            calls.append(("persist", sandbox_id, reason))

        async def record_snapshot(sandbox_id: str, *, reason: str, allow_pruning: bool) -> bool:
            calls.append(("snapshot", sandbox_id, reason))
            return True

        monkeypatch.setattr(workflow, "_get_task_processing_context", AsyncMock(return_value=context))
        for name in (
            "_update_task_run_status",
            "_track_workflow_event",
            "_post_slack_update",
            "_read_sandbox_logs",
            "_cleanup_sandbox",
            "_emit_progress",
        ):
            monkeypatch.setattr(workflow, name, AsyncMock())
        monkeypatch.setattr(workflow, "_persist_agent_memory", record_persist)
        monkeypatch.setattr(workflow, "_create_resume_snapshot", record_snapshot)

        async def fail_after_sandbox_creation() -> GetSandboxForRepositoryOutput:
            workflow._sandbox_id_for_cleanup = "sandbox-123"
            raise RuntimeError("forced failure to reach finally block")

        monkeypatch.setattr(workflow, "_get_sandbox_for_repository", fail_after_sandbox_creation)

        await workflow.run(ProcessTaskInput(run_id="run-id"))

        assert calls == expected_calls

    async def test_an_actorless_followup_keeps_the_teammate_as_the_persist_actor(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        workflow._context.task_created_by_id = 42
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", AsyncMock(return_value="delivered"))
        persist_inputs: list[Any] = []

        async def capture_activity(activity_fn, activity_input, **kwargs):
            persist_inputs.append(activity_input)
            return PersistAgentMemoryOutput(outcome="persisted")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", capture_activity)

        await workflow._dispatch_followup(
            PendingFollowup(message="take a look", artifact_ids=[], actor_user_id=99, steer=True)
        )
        await workflow._dispatch_followup(PendingFollowup(message="from an unmapped member", artifact_ids=[]))
        await workflow._persist_agent_memory("sandbox-123", reason="turn_completed")

        assert [persist_input.actor_user_id for persist_input in persist_inputs] == [99]

    async def test_a_declined_teammate_steer_leaves_the_creator_as_the_persist_actor(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        workflow._context.task_created_by_id = 42
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        monkeypatch.setattr(
            workflow, "_send_followup_to_sandbox", AsyncMock(side_effect=["delivered", STEER_DECLINED_OUTCOME])
        )
        persist_inputs: list[Any] = []

        async def capture_activity(activity_fn, activity_input, **kwargs):
            persist_inputs.append(activity_input)
            return PersistAgentMemoryOutput(outcome="persisted")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", capture_activity)

        await workflow._dispatch_followup(PendingFollowup(message="creator turn", artifact_ids=[], actor_user_id=42))
        await workflow._dispatch_followup(
            PendingFollowup(message="teammate steer", artifact_ids=[], actor_user_id=99, steer=True)
        )
        # Cancellation discards the requeued steer before its fallback delivery.
        workflow._completion_status = "cancelled"
        await workflow._finish_active_followup()
        await workflow._persist_agent_memory_at_teardown("sandbox-123")

        assert workflow._pending_followups == []
        assert [persist_input.actor_user_id for persist_input in persist_inputs] == [42]

    async def test_a_teammate_followup_waits_for_the_running_persist_before_delivery(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        workflow._context.task_created_by_id = 42
        workflow._agent_memory_persist_enabled = True
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        persist_finished = asyncio.Event()

        async def in_flight_persist() -> None:
            await persist_finished.wait()

        in_flight = asyncio.create_task(in_flight_persist())
        workflow._agent_memory_persist_task = in_flight
        persist_done_at_delivery: list[bool] = []

        async def send(**kwargs):
            persist_done_at_delivery.append(in_flight.done())
            return "delivered"

        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", send)

        dispatch = asyncio.create_task(
            workflow._dispatch_followup(PendingFollowup(message="teammate turn", artifact_ids=[], actor_user_id=99))
        )
        await asyncio.sleep(0)
        assert persist_done_at_delivery == []
        assert workflow._agent_memory_persist_enabled is False
        persist_finished.set()
        await dispatch

        assert persist_done_at_delivery == [True]

    async def test_after_a_teammate_turn_the_creator_turn_schedules_no_persist(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        workflow._context.task_created_by_id = 42
        workflow._agent_memory_persist_enabled = True
        monkeypatch.setattr(process_task_workflow_module.workflow, "now", Mock(return_value=datetime.now(UTC)))
        monkeypatch.setattr(process_task_workflow_module.workflow, "logger", Mock())
        monkeypatch.setattr(workflow, "_send_followup_to_sandbox", AsyncMock(return_value="delivered"))
        persist = AsyncMock()
        monkeypatch.setattr(workflow, "_persist_agent_memory", persist)

        await workflow._dispatch_followup(PendingFollowup(message="teammate turn", artifact_ids=[], actor_user_id=99))
        await workflow._dispatch_followup(PendingFollowup(message="creator turn", artifact_ids=[], actor_user_id=42))
        workflow._turn_completion_signal_count = 2
        workflow._schedule_agent_memory_persist("sandbox-123")

        assert workflow._agent_memory_persist_task is None
        persist.assert_not_called()

    async def test_turns_ending_during_a_persist_coalesce_into_one_trailing_persist(self, monkeypatch):
        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(github_integration_id=123, state={"mode": "interactive"})
        workflow._agent_memory_persist_enabled = True
        release = asyncio.Event()
        persisted: list[str] = []

        async def slow_persist(sandbox_id: str, *, reason: str) -> None:
            persisted.append(reason)
            await release.wait()

        monkeypatch.setattr(workflow, "_persist_agent_memory", slow_persist)

        workflow._turn_completion_signal_count = 1
        workflow._schedule_agent_memory_persist("sandbox-123")
        await asyncio.sleep(0)
        for _ in range(3):
            workflow._turn_completion_signal_count += 1
            workflow._schedule_agent_memory_persist("sandbox-123")
        release.set()
        assert workflow._agent_memory_persist_task is not None
        await workflow._agent_memory_persist_task

        assert persisted == ["turn_completed", "turn_completed"]
        assert workflow._agent_memory_persisted_turns == 4

    @pytest.mark.parametrize(
        "use_modal_resume_snapshots",
        [
            True,
            False,
        ],
    )
    async def test_get_sandbox_uses_stored_snapshot_regardless_of_legacy_modal_resume_flag(
        self,
        monkeypatch,
        use_modal_resume_snapshots,
    ):
        """Stored snapshot IDs are restored even if the legacy context field is false."""
        prior_snapshot_external_id = "im-abc123"

        workflow = ProcessTaskWorkflow()
        workflow._context = _build_context(
            github_integration_id=123,
            state={"snapshot_external_id": prior_snapshot_external_id, "resume_from_run_id": "previous-run-id"},
            use_modal_resume_snapshots=use_modal_resume_snapshots,
        )

        # Mirror what `prepare_sandbox_for_repository` produces from stored snapshot state.
        prepared = PrepareSandboxForRepositoryOutput(
            sandbox_name="sandbox-name",
            repository="posthog/posthog-js",
            github_token="ghs_fresh",
            branch=None,
            environment_variables={},
            snapshot_id=None,
            snapshot_external_id=prior_snapshot_external_id,
            used_snapshot=True,
            should_create_snapshot=False,
            shallow_clone=True,
            image_source="resume_snapshot",
            image_source_label="resume snapshot",
        )
        created = CreateSandboxForRepositoryOutput(
            sandbox_id="sandbox-123",
            sandbox_url="https://sandbox.example",
            connect_token="connect-token",
            used_snapshot=True,
        )
        activity_calls: list[object] = []

        async def fake_execute_activity(activity_fn, *args, **kwargs):
            activity_calls.append(activity_fn)
            if activity_fn is prepare_sandbox_for_repository:
                return prepared
            if activity_fn is create_sandbox_for_repository:
                return created
            if activity_fn is inject_fresh_tokens_on_resume:
                return None
            if activity_fn is emit_progress_activity:
                return None
            if activity_fn is clone_repository_in_sandbox:
                return None
            if activity_fn is checkout_branch_in_sandbox:
                return None
            raise AssertionError(f"Unexpected activity call: {activity_fn}")

        monkeypatch.setattr(process_task_workflow_module.workflow, "execute_activity", fake_execute_activity)

        await workflow._get_sandbox_for_repository()

        assert inject_fresh_tokens_on_resume in activity_calls


class TestContinueAsNew:
    """continue_as_new must only fire from a clean idle point and only when enabled, and the
    loop state it carries must survive the hand-off."""

    def _idle_enabled_workflow(self, *, threshold: int = 0) -> ProcessTaskWorkflow:
        wf = ProcessTaskWorkflow()
        ctx = _build_context(github_integration_id=123)
        ctx.continue_as_new_enabled = True
        ctx.continue_as_new_history_threshold = threshold
        wf._context = ctx
        return wf

    async def test_agent_state_tracks_end_of_turn(self) -> None:
        workflow_instance = ProcessTaskWorkflow()

        await workflow_instance.agent_state_changed(True)
        assert workflow_instance._agent_active is True
        assert workflow_instance._end_of_turn_received is False

        await workflow_instance.agent_state_changed(False)
        assert (workflow_instance._agent_active, workflow_instance._end_of_turn_received) == (False, True)

    def test_build_and_restore_round_trips_loop_state(self, monkeypatch) -> None:
        chain_start = datetime(2026, 7, 16, 9, 0, tzinfo=UTC)
        monkeypatch.setattr(
            process_task_workflow_module.workflow, "info", Mock(return_value=Mock(start_time=chain_start))
        )
        wf = self._idle_enabled_workflow()
        wf.context.sandbox_backend = "hogland"
        wf._sandbox_url = "https://sandbox.example"
        wf._sandbox_connect_token = "tok"
        wf._ci_repetitions = 2
        wf._ci_idle_skips = 1
        wf._pr_fingerprint = "fp-1"
        wf._pr_progress_emitted = True
        wf._ci_resume_snapshot_created = True
        wf._first_user_message_received = True
        wf._is_agent_design_enabled = True
        wf._dev_stack_preview_enabled = True
        wf._last_active_time = datetime(2026, 7, 16, 10, 30, tzinfo=UTC)
        wf._agent_active = False
        wf._end_of_turn_received = True
        wf._last_agent_heartbeat_at = datetime(2026, 7, 16, 10, 29, tzinfo=UTC)
        wf._sandbox_rotation_idle = True
        wf._sandbox_ttl_expires_at = datetime(2026, 7, 16, 15, 0, tzinfo=UTC)
        wf._sandbox_ttl_snapshot_saved = True
        wf._first_command_dispatched_recorded = True
        wf._first_agent_activity_recorded = True
        wf._boot_path = "overlap"
        wf._image_source = "base_image"
        wf._agent_ready_at = datetime(2026, 7, 16, 9, 1, tzinfo=UTC)
        wf._agent_boot_interaction_telemetry_enabled = True
        wf._slack_thread_context = {"channel": "C1"}
        wf._posthog_mcp_scopes = "full"
        wf._agent_memory_persist_enabled = True
        wf._agent_memory_last_actor_user_id = 99
        wf.context.agent_egress_maintain_for_run = True

        resumed_input = wf._build_resumed_input(ProcessTaskInput(run_id="run-id", create_pr=False), sandbox_id="sb-1")

        assert resumed_input.prewarmed is False
        assert resumed_input.slack_thread_context == {"channel": "C1"}
        assert resumed_input.posthog_mcp_scopes == "full"
        rs = resumed_input.resumed_sandbox
        assert rs is not None
        assert (rs.sandbox_id, rs.sandbox_url, rs.connect_token) == ("sb-1", "https://sandbox.example", "tok")
        assert rs.sandbox_backend == "hogland"
        assert rs.agent_egress_maintain_for_run is True

        restored = ProcessTaskWorkflow()
        restored._context = dataclasses.replace(wf.context)
        restored._restore_resumed_state(rs)
        # A teammate now steering the run makes the reloaded context ineligible; the chain keeps
        # the first execution's decision and leaves the per-persist actor check to the activity.
        restored.context.persist_agent_memory_enabled = False
        assert restored._agent_memory_eligible(rs) is True
        assert restored._agent_memory_last_actor_user_id == 99

        assert restored._ci_repetitions == 2
        assert restored._ci_idle_skips == 1
        assert restored._pr_fingerprint == "fp-1"
        assert restored._pr_progress_emitted is True
        assert restored._ci_resume_snapshot_created is True
        assert restored._first_user_message_received is True
        assert restored._is_agent_design_enabled is True
        assert restored._dev_stack_preview_enabled is True
        # The datetime survives the ISO round-trip.
        assert restored._last_active_time == datetime(2026, 7, 16, 10, 30, tzinfo=UTC)
        assert restored._agent_active is False
        assert restored._end_of_turn_received is True
        assert restored._sandbox_rotation_idle is True
        assert restored._last_agent_heartbeat_at == datetime(2026, 7, 16, 10, 29, tzinfo=UTC)
        assert restored._sandbox_ttl_expires_at == datetime(2026, 7, 16, 15, 0, tzinfo=UTC)
        assert restored._sandbox_ttl_snapshot_saved is True
        assert restored._first_command_dispatched_recorded is True
        assert restored._first_agent_activity_recorded is True
        assert restored._boot_path == "overlap"
        assert restored._image_source == "base_image"
        assert restored._agent_ready_at == datetime(2026, 7, 16, 9, 1, tzinfo=UTC)
        assert restored._agent_boot_interaction_telemetry_enabled is True
        legacy_restored = ProcessTaskWorkflow()
        legacy_restored._agent_boot_interaction_telemetry_enabled = True
        legacy_restored._restore_resumed_state(dataclasses.replace(rs, agent_boot_interaction_telemetry_enabled=None))
        assert legacy_restored._agent_boot_interaction_telemetry_enabled is False
        # The wall-clock cap anchors on the chain start, so the first execution seeds it from
        # its own start_time and every later continuation carries that same value forward.
        assert restored._chain_started_at == chain_start
        assert restored._chain_start_time() == chain_start
        second_hop = restored._build_resumed_input(ProcessTaskInput(run_id="run-id"), sandbox_id="sb-2")
        assert second_hop.resumed_sandbox is not None
        assert second_hop.resumed_sandbox.chain_started_at == chain_start.isoformat()
        assert second_hop.resumed_sandbox.ci_resume_snapshot_created is True

    @parameterized.expand(
        [
            ("task_completed", lambda wf: setattr(wf, "_task_completed", True)),
            ("sandbox_gone", lambda wf: setattr(wf, "_sandbox_gone", True)),
            (
                "pending_followup",
                lambda wf: setattr(wf, "_pending_followup", PendingFollowup(message="m", artifact_ids=[])),
            ),
            (
                "pending_followups",
                lambda wf: wf._pending_followups.append(PendingFollowup(message="m", artifact_ids=[])),
            ),
            ("heartbeat_pending", lambda wf: setattr(wf, "_heartbeat_received", True)),
            ("client_activity_pending", lambda wf: setattr(wf, "_client_activity_received", True)),
            ("slack_relay_active", lambda wf: setattr(wf, "_current_slack_relay_workflow_id", "relay-1")),
        ]
    )
    def test_does_not_continue_when_not_idle(self, _name: str, mutate) -> None:
        wf = self._idle_enabled_workflow(threshold=1)
        mutate(wf)
        # Each of these short-circuits before workflow.info(), so no workflow env is needed.
        assert wf._should_continue_as_new("sb-1") is False

    def test_does_not_continue_when_disabled(self) -> None:
        wf = self._idle_enabled_workflow(threshold=1)
        wf.context.continue_as_new_enabled = False
        assert wf._should_continue_as_new("sb-1") is False

    def test_does_not_continue_without_sandbox(self) -> None:
        wf = self._idle_enabled_workflow(threshold=1)
        assert wf._should_continue_as_new(None) is False

    def test_continues_when_history_over_threshold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wf = self._idle_enabled_workflow(threshold=100)
        fake_info = Mock()
        fake_info.get_current_history_length.return_value = 100
        fake_info.is_continue_as_new_suggested.return_value = False
        monkeypatch.setattr(process_task_workflow_module.workflow, "info", lambda: fake_info)
        assert wf._should_continue_as_new("sb-1") is True

    def test_continues_when_temporal_suggests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        wf = self._idle_enabled_workflow(threshold=0)  # threshold off — fall back to the SDK signal
        fake_info = Mock()
        fake_info.is_continue_as_new_suggested.return_value = True
        monkeypatch.setattr(process_task_workflow_module.workflow, "info", lambda: fake_info)
        assert wf._should_continue_as_new("sb-1") is True
