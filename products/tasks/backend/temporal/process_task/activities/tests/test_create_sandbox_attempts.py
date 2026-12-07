import asyncio
import contextlib
import dataclasses
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

import pytest
import time_machine
from unittest.mock import MagicMock

from django.utils import timezone

from asgiref.sync import async_to_sync
from pytest_mock import MockerFixture

from posthog.test.waiting import wait_until

from products.tasks.backend.exceptions import SandboxCreationAttemptTimedOutError
from products.tasks.backend.logic.services import sandbox_teardown as sandbox_teardown_module
from products.tasks.backend.logic.services.connection_token import reset_sandbox_jwt_key_cache
from products.tasks.backend.logic.services.sandbox import AgentServerResult, Sandbox, SandboxConfig
from products.tasks.backend.logic.services.sandbox_housekeeping import SandboxHousekeeping
from products.tasks.backend.models import SandboxSession, TaskRun
from products.tasks.backend.temporal.process_task import sandbox_connection as sandbox_connection_module
from products.tasks.backend.temporal.process_task.activities import provision_sandbox as provision_sandbox_module
from products.tasks.backend.temporal.process_task.activities.get_task_processing_context import TaskProcessingContext
from products.tasks.backend.temporal.process_task.activities.provision_sandbox import (
    CreateSandboxForRepositoryInput,
    CreateSandboxForRepositoryOutput,
    PrepareSandboxForRepositoryOutput,
    create_sandbox_for_repository,
)
from products.tasks.backend.tests.test_api import TEST_RSA_PRIVATE_KEY


@pytest.fixture(autouse=True)
def sandbox_jwt_key(settings) -> Iterator[None]:
    settings.SANDBOX_JWT_PRIVATE_KEY = TEST_RSA_PRIVATE_KEY
    reset_sandbox_jwt_key_cache()
    yield
    reset_sandbox_jwt_key_cache()


def _provider_sandbox(mocker: MockerFixture, sandbox_id: str) -> MagicMock:
    sandbox = mocker.Mock(id=sandbox_id, config=SandboxConfig(name="task-sandbox"))
    sandbox.get_connect_credentials.return_value = AgentServerResult(
        url=f"https://{sandbox_id}.sandbox.example.com", token="fake-connect-token"
    )
    sandbox.run_post_create_housekeeping.return_value = SandboxHousekeeping(
        agent_version=None,
        cpu_billing_sampler_started=True,
        cpu_usage_usec=0,
        billed_cpu_usage_usec=0,
        cpu_usage_measured_at=timezone.now(),
    )
    sandbox.launch_dev_stack_bootstrap.return_value = False
    sandbox.exit_status.return_value = None
    sandbox.read_cpu_usage_usec.return_value = None
    sandbox.read_billed_cpu_usage_usec.return_value = None
    return sandbox


def _open_session(task_run: TaskRun, sandbox_id: str, created_at: datetime) -> SandboxSession:
    return SandboxSession.objects.for_team(task_run.team_id).create(
        team_id=task_run.team_id,
        task_run=task_run,
        sandbox_id=sandbox_id,
        cpu_cores=2,
        memory_gb=4,
        ttl_seconds=21600,
        created_at=created_at,
        ttl_expires_at=created_at + timedelta(hours=6),
    )


def _open_sandbox_ids(task_run: TaskRun) -> set[str]:
    return set(
        SandboxSession.objects.for_team(task_run.team_id)
        .filter(task_run=task_run, ended_at__isnull=True)
        .values_list("sandbox_id", flat=True)
    )


def _run_create_attempt(
    mocker: MockerFixture,
    activity_environment,
    task_context: TaskProcessingContext,
    created: MagicMock,
    *,
    create: MagicMock | None = None,
    existing: tuple[MagicMock, ...] = (),
    cancellation_scope: Callable[[object], contextlib.AbstractContextManager[None]] | None = None,
    find_ids_by_tags: Callable[[dict[str, str]], list[str]] = lambda _: [],
    **info,
) -> CreateSandboxForRepositoryOutput:
    provider = {sandbox.id: sandbox for sandbox in (created, *existing)}
    mocker.patch.object(Sandbox, "get_by_id", side_effect=lambda sandbox_id: provider[sandbox_id])
    mocker.patch.object(
        provision_sandbox_module,
        "get_sandbox_class_for_sandbox_id",
        return_value=mocker.Mock(get_by_id=lambda sandbox_id: provider[sandbox_id]),
    )
    sandbox_class = mocker.Mock(
        supports_creation_cancellation=cancellation_scope is not None,
        creation_cancellation_scope=cancellation_scope,
        create=create or mocker.Mock(return_value=created),
        get_by_id=lambda sandbox_id: provider[sandbox_id],
        find_ids_by_tags=find_ids_by_tags,
    )
    for module in (provision_sandbox_module, sandbox_teardown_module):
        mocker.patch.object(module, "get_sandbox_class_for_run_backend", return_value=sandbox_class)
    activity_environment.info = dataclasses.replace(
        activity_environment.info, **{"start_to_close_timeout": timedelta(minutes=5), **info}
    )
    prepared = PrepareSandboxForRepositoryOutput(
        sandbox_name="task-sandbox",
        repository=task_context.repository,
        github_token="fake-github-token",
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
    return async_to_sync(activity_environment.run)(
        create_sandbox_for_repository, CreateSandboxForRepositoryInput(context=task_context, prepared=prepared)
    )


@pytest.mark.django_db(transaction=True)
def test_a_retried_create_destroys_the_sandbox_an_earlier_attempt_left_open(
    mocker: MockerFixture, activity_environment, task_context: TaskProcessingContext, test_task_run: TaskRun
) -> None:
    now = timezone.now()
    first_scheduled = now - timedelta(minutes=12)
    started = now - timedelta(minutes=6)
    live = _open_session(test_task_run, "sb-live-before-rotation", first_scheduled - timedelta(minutes=30))
    abandoned = _open_session(test_task_run, "sb-abandoned-attempt", first_scheduled + timedelta(minutes=5))
    newer = _open_session(test_task_run, "sb-newer-attempt", started + timedelta(minutes=5))
    abandoned_sandbox = _provider_sandbox(mocker, abandoned.sandbox_id)
    retried_sandbox = _provider_sandbox(mocker, "sb-retried-attempt")

    result = _run_create_attempt(
        mocker,
        activity_environment,
        task_context,
        retried_sandbox,
        existing=(abandoned_sandbox,),
        attempt=2,
        scheduled_time=first_scheduled,
        started_time=started,
        start_to_close_timeout=timedelta(minutes=10),
    )

    abandoned.refresh_from_db()
    assert result.sandbox_id == retried_sandbox.id
    assert _open_sandbox_ids(test_task_run) == {live.sandbox_id, newer.sandbox_id, retried_sandbox.id}
    assert abandoned.ended_reason == SandboxSession.EndedReason.CLEANUP
    abandoned_sandbox.destroy.assert_called_once_with()
    retried_sandbox.destroy.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_a_retry_whose_cleanup_outlives_its_timeout_creates_no_sandbox(
    mocker: MockerFixture, activity_environment, task_context: TaskProcessingContext, test_task_run: TaskRun
) -> None:
    now = timezone.now()
    abandoned = _open_session(test_task_run, "sb-abandoned-attempt", now - timedelta(minutes=1))
    abandoned_sandbox = _provider_sandbox(mocker, abandoned.sandbox_id)
    create = mocker.Mock()

    with time_machine.travel(now, tick=False) as traveller:
        abandoned_sandbox.destroy.side_effect = lambda: traveller.shift(timedelta(minutes=6))
        with pytest.raises(SandboxCreationAttemptTimedOutError):
            _run_create_attempt(
                mocker,
                activity_environment,
                task_context,
                _provider_sandbox(mocker, "sb-never-created"),
                create=create,
                existing=(abandoned_sandbox,),
                attempt=2,
                scheduled_time=now - timedelta(minutes=6),
                started_time=now,
            )

    create.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "slow_step,during_stall,destroy_fails",
    [
        ("create", "retry_publishes", False),
        ("run_post_create_housekeeping", "retry_publishes", False),
        ("launch_dev_stack_bootstrap", "retry_publishes", False),
        ("get_primary_sandbox_jwt_kid", "retry_publishes", False),
        ("get_primary_sandbox_jwt_kid", "retry_claims_the_run", False),
        ("read_cpu_usage_usec", "retry_claims_the_run", False),
        ("read_cpu_usage_usec", "nothing", False),
        ("read_cpu_usage_usec", "nothing", True),
    ],
)
def test_a_create_attempt_that_outlives_its_timeout_destroys_its_sandbox(
    mocker: MockerFixture,
    activity_environment,
    task_context: TaskProcessingContext,
    test_task_run: TaskRun,
    slow_step: str,
    during_stall: str,
    destroy_fails: bool,
) -> None:
    late_sandbox = _provider_sandbox(mocker, "sb-late-attempt")
    if destroy_fails:
        late_sandbox.destroy.side_effect = RuntimeError("provider refused termination")
    late_sandbox.run_post_create_housekeeping.return_value = dataclasses.replace(
        late_sandbox.run_post_create_housekeeping.return_value, cpu_usage_usec=None
    )
    live_state = {
        "sandbox_id": "sb-live",
        "sandbox_url": "https://sb-live.example.com",
        "agent_version": "live-agent-version",
    }
    retry_state = {
        "sandbox_id": "sb-retried-attempt",
        "sandbox_url": "https://sb-retried-attempt.example.com",
        "agent_version": "retry-agent-version",
    }
    TaskRun.update_state_atomic(test_task_run.id, updates=live_state)
    with time_machine.travel(timezone.now(), tick=False) as traveller:

        def stall(result: object) -> object:
            info = activity_environment.info
            if during_stall == "retry_claims_the_run":
                claim = {"workflow_run_id": info.workflow_run_id, "activity_id": info.activity_id, "attempt": 2}
                TaskRun.update_state_atomic(test_task_run.id, updates={"sandbox_creation_attempt": claim})
                return result
            traveller.shift(timedelta(minutes=6))
            if during_stall == "retry_publishes":
                TaskRun.update_state_atomic(test_task_run.id, updates=retry_state)
            return result

        create = mocker.Mock(return_value=late_sandbox)
        if slow_step == "create":
            slow_call = create
        elif slow_step == "get_primary_sandbox_jwt_kid":
            slow_call = mocker.patch.object(
                sandbox_connection_module,
                slow_step,
                return_value=sandbox_connection_module.get_primary_sandbox_jwt_kid(),
            )
        else:
            slow_call = getattr(late_sandbox, slow_step)
        slow_call.side_effect = lambda *_: stall(slow_call.return_value)

        with pytest.raises(SandboxCreationAttemptTimedOutError):
            _run_create_attempt(
                mocker,
                activity_environment,
                task_context,
                late_sandbox,
                create=create,
                scheduled_time=timezone.now(),
                started_time=timezone.now(),
            )

    test_task_run.refresh_from_db()
    expected_state = retry_state if during_stall == "retry_publishes" else live_state
    assert _open_sandbox_ids(test_task_run) == set()
    assert {key: test_task_run.state.get(key) for key in expected_state} == expected_state
    late_sandbox.destroy.assert_called_once_with()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "cancelled_during,routing_left_on",
    [("create", "sb-live"), ("the_final_log", None)],
)
def test_a_create_cancelled_mid_flight_destroys_its_sandbox_and_closes_its_session(
    mocker: MockerFixture,
    activity_environment,
    task_context: TaskProcessingContext,
    test_task_run: TaskRun,
    cancelled_during: str,
    routing_left_on: str | None,
) -> None:
    cancelled_sandbox = _provider_sandbox(mocker, "sb-cancelled-attempt")
    TaskRun.update_state_atomic(
        test_task_run.id, updates={"sandbox_id": "sb-live", "sandbox_url": "https://sb-live.example.com"}
    )
    loops: list[asyncio.AbstractEventLoop] = []
    cancel_events: list = []
    mocker.patch.object(
        provision_sandbox_module.activity, "heartbeat", side_effect=lambda *_: loops.append(asyncio.get_running_loop())
    )

    @contextlib.contextmanager
    def cancellation_scope(event) -> Iterator[None]:
        cancel_events.append(event)
        yield

    def cancel_the_activity(result: object = None) -> object:
        loops[0].call_soon_threadsafe(activity_environment.cancel)
        assert cancel_events[0].wait(timeout=5)
        return result

    create = mocker.Mock(return_value=cancelled_sandbox)
    if cancelled_during == "create":
        create.side_effect = lambda *_: cancel_the_activity(cancelled_sandbox)
        mocker.patch.object(provision_sandbox_module, "SANDBOX_CREATION_CANCELLATION_WAIT_SECONDS", 0)
    else:
        mocker.patch.object(
            provision_sandbox_module,
            "log_with_activity_context",
            side_effect=lambda message, **_: (
                cancel_the_activity() if message.startswith("Sandbox provisioned") else None
            ),
        )
    clear_state = mocker.spy(TaskRun, "clear_sandbox_connection_state_atomic")

    with pytest.raises(asyncio.CancelledError):
        _run_create_attempt(
            mocker,
            activity_environment,
            task_context,
            cancelled_sandbox,
            create=create,
            cancellation_scope=cancellation_scope,
            scheduled_time=timezone.now(),
            started_time=timezone.now(),
        )

    wait_until(lambda: clear_state.spy_return is not None, message="the sandbox was never cleaned up")
    test_task_run.refresh_from_db()
    assert _open_sandbox_ids(test_task_run) == set()
    assert test_task_run.state.get("sandbox_id") == routing_left_on
    cancelled_sandbox.destroy.assert_called_once_with()


class WorkerDied(BaseException):
    pass


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("reclaimed_by", ["retry", "teardown_sweep"])
def test_a_sandbox_whose_worker_died_before_recording_a_session_is_destroyed(
    mocker: MockerFixture,
    activity_environment,
    task_context: TaskProcessingContext,
    test_task_run: TaskRun,
    reclaimed_by: str,
) -> None:
    now = timezone.now()
    first_scheduled = now - timedelta(minutes=12)
    orphan = _provider_sandbox(mocker, "sb-orphan-of-a-dead-worker")
    provider_tags: dict[str, dict[str, str]] = {}

    def create_then_die(config: SandboxConfig) -> None:
        provider_tags[orphan.id] = dict(config.metadata or {})
        raise WorkerDied

    def find_ids_by_tags(tags: dict[str, str]) -> list[str]:
        return [sandbox_id for sandbox_id, held in provider_tags.items() if tags.items() <= held.items()]

    with time_machine.travel(first_scheduled + timedelta(minutes=1), tick=False), pytest.raises(WorkerDied):
        _run_create_attempt(
            mocker,
            activity_environment,
            task_context,
            orphan,
            create=mocker.Mock(side_effect=create_then_die),
            find_ids_by_tags=find_ids_by_tags,
            scheduled_time=first_scheduled,
            started_time=first_scheduled,
        )

    if reclaimed_by == "retry":
        retried = _provider_sandbox(mocker, "sb-retried-attempt")
        _run_create_attempt(
            mocker,
            activity_environment,
            task_context,
            retried,
            existing=(orphan,),
            find_ids_by_tags=find_ids_by_tags,
            attempt=2,
            scheduled_time=first_scheduled,
            started_time=now - timedelta(minutes=6),
            start_to_close_timeout=timedelta(minutes=10),
        )
        orphan.destroy.assert_called_once_with()
        with time_machine.travel(now + timedelta(hours=2), tick=False):
            sandbox_teardown_module.retry_pending_sandbox_teardowns()
        retried.destroy.assert_not_called()
    else:
        with time_machine.travel(now + timedelta(hours=2), tick=False):
            sandbox_teardown_module.retry_pending_sandbox_teardowns()

    orphan.destroy.assert_called_once_with()


@pytest.mark.django_db(transaction=True)
def test_a_sandbox_whose_destroy_failed_is_destroyed_by_a_later_teardown_sweep(
    mocker: MockerFixture, activity_environment, task_context: TaskProcessingContext, test_task_run: TaskRun
) -> None:
    late_sandbox = _provider_sandbox(mocker, "sb-late-attempt")
    late_sandbox.destroy.side_effect = [RuntimeError("provider refused termination")] * 2 + [None]
    late_sandbox.run_post_create_housekeeping.return_value = dataclasses.replace(
        late_sandbox.run_post_create_housekeeping.return_value, cpu_usage_usec=None
    )
    now = timezone.now()
    with time_machine.travel(now, tick=False) as traveller:
        late_sandbox.read_cpu_usage_usec.side_effect = lambda: traveller.shift(timedelta(minutes=6))
        with pytest.raises(SandboxCreationAttemptTimedOutError):
            _run_create_attempt(
                mocker, activity_environment, task_context, late_sandbox, scheduled_time=now, started_time=now
            )

    assert _open_sandbox_ids(test_task_run) == set()
    with time_machine.travel(now + timedelta(hours=2), tick=False):
        for _ in range(3):
            sandbox_teardown_module.retry_pending_sandbox_teardowns()
    assert late_sandbox.destroy.call_count == 3
