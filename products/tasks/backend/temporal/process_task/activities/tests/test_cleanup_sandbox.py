import os
import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from datetime import timedelta

import pytest
from unittest.mock import patch

from django.db import OperationalError, connection
from django.utils import timezone

import responses
from asgiref.sync import async_to_sync
from modal.exception import NotFoundError
from pytest_mock import MockerFixture

from products.tasks.backend.exceptions import SandboxNotFoundError
from products.tasks.backend.facade.billing import get_task_run_cost
from products.tasks.backend.logic.services.gateway_usage import record_gateway_routing
from products.tasks.backend.logic.services.sandbox import Sandbox, SandboxConfig, SandboxTemplate
from products.tasks.backend.logic.stream.redis_stream import TaskRunRedisStream, get_task_run_stream_key
from products.tasks.backend.models import AgentEgressRegistration, SandboxSession, TaskRun
from products.tasks.backend.temporal.process_task.activities.cleanup_sandbox import (
    CleanupSandboxInput,
    cleanup_sandbox,
    cleanup_sandbox_now,
)


@pytest.mark.django_db
def test_cleanup_sandbox_skips_agent_server_shutdown_for_regular_cleanup(activity_environment, mocker):
    sandbox = mocker.Mock(id="sandbox-123")
    get_by_id = mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)

    async_to_sync(activity_environment.run)(cleanup_sandbox, CleanupSandboxInput(sandbox_id="sandbox-123"))

    get_by_id.assert_called_once_with("sandbox-123")
    sandbox.execute.assert_not_called()
    sandbox.destroy.assert_called_once_with()


@pytest.mark.django_db
def test_cleanup_sandbox_records_cpu_usage_before_destroy(activity_environment, mocker):
    sandbox = mocker.Mock(id="sandbox-123")
    sandbox.read_cpu_usage_usec.return_value = 12_345_678
    sandbox.read_billed_cpu_usage_usec.return_value = 15_000_000
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)
    close_session = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.close_sandbox_session"
    )

    async_to_sync(activity_environment.run)(cleanup_sandbox, CleanupSandboxInput(sandbox_id="sandbox-123"))

    sandbox.read_cpu_usage_usec.assert_called_once_with()
    sandbox.destroy.assert_called_once_with()
    close_session.assert_called_once_with(
        "sandbox-123",
        reason="cleanup",
        cpu_usage_usec=12_345_678,
        billed_cpu_usage_usec=15_000_000,
        cpu_usage_measured_at=mocker.ANY,
    )


@pytest.mark.django_db
def test_cleanup_sandbox_ignores_cpu_usage_read_failure(activity_environment, mocker):
    sandbox = mocker.Mock(id="sandbox-123")
    sandbox.read_cpu_usage_usec.side_effect = RuntimeError("unavailable")
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)

    async_to_sync(activity_environment.run)(cleanup_sandbox, CleanupSandboxInput(sandbox_id="sandbox-123"))

    sandbox.destroy.assert_called_once_with()


@pytest.mark.django_db
def test_cleanup_sandbox_requests_agent_server_shutdown_when_completing_stream(activity_environment, mocker):
    sandbox = mocker.Mock(id="sandbox-123")
    sandbox.stop_agent_server.return_value.exit_code = 0
    get_by_id = mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)

    async_to_sync(activity_environment.run)(
        cleanup_sandbox,
        CleanupSandboxInput(sandbox_id="sandbox-123", complete_stream_on_cleanup=True),
    )

    get_by_id.assert_called_once_with("sandbox-123")
    sandbox.stop_agent_server.assert_called_once_with()
    sandbox.execute.assert_not_called()
    sandbox.destroy.assert_called_once_with()


@pytest.fixture
def egress_registration(test_task_run: TaskRun) -> AgentEgressRegistration:
    return AgentEgressRegistration.objects.for_team(test_task_run.team_id).create(
        team_id=test_task_run.team_id,
        task_run=test_task_run,
        sandbox_id="sandbox-123",
        execution_id=uuid.uuid4(),
        region="test",
        actor_id=1,
        actor_epoch=1,
        authority="egress.example.com",
        relay_key_sha256="A" * 43,
        lease_expires_at=timezone.now() + timedelta(seconds=30),
    )


@pytest.fixture
def accounting_session(test_task_run):
    record_gateway_routing(run_id=test_task_run.id, team_id=test_task_run.team_id, uses_gateway=True)
    now = timezone.now()
    return SandboxSession.objects.for_team(test_task_run.team_id).create(
        team_id=test_task_run.team_id,
        task_run=test_task_run,
        sandbox_id="sandbox-123",
        cpu_cores=2,
        memory_gb=4,
        ttl_seconds=600,
        created_at=now - timedelta(minutes=2),
        ttl_expires_at=now + timedelta(minutes=8),
        user_attributed_at=now - timedelta(minutes=2),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "environment,uses_gateway,lookup_fails,strict,revocation_fails",
    [
        (TaskRun.Environment.CLOUD, True, False, True, False),
        (TaskRun.Environment.CLOUD, False, False, True, False),
        (TaskRun.Environment.LOCAL, False, False, True, False),
        (TaskRun.Environment.CLOUD, True, True, True, False),
        (TaskRun.Environment.CLOUD, True, False, False, False),
        (TaskRun.Environment.CLOUD, True, False, True, True),
        (TaskRun.Environment.CLOUD, True, False, False, True),
    ],
)
def test_cleanup_sandbox_closes_session_after_cleanup_error(
    mocker: MockerFixture,
    test_task_run: TaskRun,
    accounting_session: SandboxSession,
    egress_registration: AgentEgressRegistration,
    environment: TaskRun.Environment,
    uses_gateway: bool,
    lookup_fails: bool,
    strict: bool,
    revocation_fails: bool,
) -> None:
    if not uses_gateway:
        test_task_run.state = {}
        test_task_run.environment = environment
        test_task_run.save(update_fields=["state", "environment"])
    routing = {
        "sandbox_id": "sandbox-123",
        "sandbox_backend": "modal",
        "sandbox_url": "https://sandbox.example.com",
        "sandbox_connect_token": "fake-token",
        "sandbox_jwt_kid": "fake-key",
    }
    test_task_run.state = {**test_task_run.state, **routing}
    test_task_run.save(update_fields=["state"])
    sandbox = mocker.Mock(id="sandbox-123")
    sandbox.read_cpu_usage_usec.return_value = 12_345_678
    sandbox.read_billed_cpu_usage_usec.return_value = 15_000_000
    sandbox.destroy.side_effect = None if revocation_fails else RuntimeError("cleanup failed")
    mocker.patch.object(
        Sandbox,
        "get_by_id",
        side_effect=RuntimeError("cleanup failed") if lookup_fails else None,
        return_value=sandbox,
    )
    publish_complete = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete"
    )
    closed_at = timezone.now()

    def revocation_outage(
        execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
    ) -> object:
        if revocation_fails and sql.startswith(f'UPDATE "{AgentEgressRegistration._meta.db_table}"'):
            raise OperationalError("revocation failed")
        return execute(sql, params, many, context)

    for attempt in range(2):
        with (
            connection.execute_wrapper(revocation_outage),
            patch("django.utils.timezone.now", return_value=closed_at + timedelta(minutes=attempt)),
        ):
            error_type = OperationalError if revocation_fails else RuntimeError
            error_message = "revocation failed" if revocation_fails else "cleanup failed"
            with pytest.raises(error_type, match=error_message) if strict else nullcontext():
                cleanup_sandbox_now(
                    CleanupSandboxInput(
                        sandbox_id="sandbox-123",
                        run_id=str(test_task_run.id),
                        complete_stream_on_cleanup=strict,
                    ),
                )
            accounting_session.refresh_from_db()
            assert accounting_session.ended_at == closed_at
            egress_registration.refresh_from_db()
            assert egress_registration.revoked is not revocation_fails
            assert egress_registration.revoked_at == (None if revocation_fails else closed_at)
            assert egress_registration.revoked_by == (None if revocation_fails else "tasks-worker")
            assert egress_registration.revocation_reason == (None if revocation_fails else "sandbox_cleanup")
            test_task_run.refresh_from_db()
            assert {key: test_task_run.state[key] for key in routing} == routing
            if environment == TaskRun.Environment.CLOUD:
                assert (
                    test_task_run.state["compute_cost"]
                    == get_task_run_cost(run_id=test_task_run.id, team_id=test_task_run.team_id).compute_cost
                )

    assert sandbox.destroy.call_count == (0 if lookup_fails else 2)
    if not lookup_fails:
        assert accounting_session.provider_cpu_usage_usec == 12_345_678
        assert accounting_session.provider_billed_cpu_usage_usec == 15_000_000
    publish_complete.assert_not_called()

    if revocation_fails:
        mocker.patch.object(
            Sandbox,
            "get_by_id",
            side_effect=SandboxNotFoundError(
                "Sandbox sandbox-123 not found", {"sandbox_id": "sandbox-123"}, cause=RuntimeError("not found")
            ),
        )
        cleanup_sandbox_now(CleanupSandboxInput(sandbox_id="sandbox-123", run_id=str(test_task_run.id)))
        test_task_run.refresh_from_db()
        assert not routing.keys() & test_task_run.state.keys()
        egress_registration.refresh_from_db()
        assert egress_registration.revoked
        assert egress_registration.revoked_at is not None
        assert egress_registration.revoked_by == "tasks-worker"
        assert egress_registration.revocation_reason == "sandbox_cleanup"


@pytest.mark.django_db
def test_cleanup_sandbox_destroys_before_accounting_lookup(
    mocker: MockerFixture, test_task_run: TaskRun, accounting_session: SandboxSession
) -> None:
    sandbox = mocker.Mock(id="sandbox-123")
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)

    destroyed_at_lookup: list[bool] = []

    def unavailable(*args: object, **kwargs: object) -> None:
        destroyed_at_lookup.append(sandbox.destroy.called)
        raise OperationalError("unavailable")

    with patch.object(TaskRun.objects, "filter", side_effect=unavailable):
        cleanup_sandbox_now(CleanupSandboxInput(sandbox_id="sandbox-123", run_id=str(test_task_run.id)))

    sandbox.destroy.assert_called_once_with()
    assert destroyed_at_lookup == [True]
    accounting_session.refresh_from_db()
    assert accounting_session.ended_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "run_status,ended_ago,gateway_answer,revoke_requested,hashes_left",
    [
        (TaskRun.Status.COMPLETED, timedelta(minutes=5), {"json": {"revoked": True}}, True, False),
        (TaskRun.Status.COMPLETED, timedelta(minutes=70), {"json": {"revoked": True}}, True, False),
        (TaskRun.Status.IN_PROGRESS, None, {"json": {"revoked": True}}, False, True),
        (TaskRun.Status.COMPLETED, timedelta(minutes=5), {"body": RuntimeError("gateway client broke")}, True, True),
    ],
    ids=[
        "ended_run",
        "run_that_ended_before_the_sweep_window",
        "live_run_that_left_an_old_sandbox",
        "revoke_that_raises",
    ],
)
def test_cleanup_sandbox_revokes_gateway_tokens_only_for_an_ended_run(
    mocker: MockerFixture,
    settings,
    test_task_run: TaskRun,
    run_status: str,
    ended_ago: timedelta | None,
    gateway_answer: dict,
    revoke_requested: bool,
    hashes_left: bool,
) -> None:
    token_hash = "a" * 64
    settings.SANDBOX_AI_GATEWAY_URL = "https://ai-gateway.example.com"
    settings.SANDBOX_AI_GATEWAY_MINT_KEY = "phs_test_mint"
    TaskRun.objects.filter(id=test_task_run.id).update(
        status=run_status,
        environment=TaskRun.Environment.CLOUD,
        completed_at=timezone.now() - ended_ago if ended_ago else None,
        state={"gateway_token_hashes": [token_hash]},
    )
    mocker.patch.object(Sandbox, "get_by_id", return_value=mocker.Mock(id="sandbox-123"))
    mocker.patch(
        "products.tasks.backend.stale_runs.posthoganalytics.get_feature_flag_payload",
        return_value={test_task_run.task.profile or "none": "enforce"},
    )

    with responses.RequestsMock(assert_all_requests_are_fired=False) as gateway:
        gateway.post("https://ai-gateway.example.com/v1/tokens/revoke", **gateway_answer)
        cleanup_sandbox_now(CleanupSandboxInput(sandbox_id="sandbox-123", run_id=str(test_task_run.id)))
        revoke_requests = [json.loads(call.request.body) for call in gateway.calls]

    test_task_run.refresh_from_db()
    assert revoke_requests == ([{"token_hashes": [token_hash]}] if revoke_requested else [])
    assert ("gateway_token_hashes" in test_task_run.state) is hashes_left


@pytest.mark.django_db
@pytest.mark.parametrize("complete_stream,uses_gateway", [(False, True), (True, True), (True, False)])
def test_cleanup_sandbox_persists_compute_without_waiting_for_gateway_usage(
    mocker, test_task_run, accounting_session, complete_stream, uses_gateway
):
    test_task_run.refresh_from_db()
    test_task_run.state["unprocessed_request_ids"] = ["pending-request"]
    if not uses_gateway:
        test_task_run.state = {"token_cost_incomplete": True}
    test_task_run.save(update_fields=["state"])
    sandbox = mocker.Mock(id="sandbox-123")
    sandbox.stop_agent_server.return_value.exit_code = 0
    sandbox.read_cpu_usage_usec.return_value = None
    sandbox.read_billed_cpu_usage_usec.return_value = None
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)
    gateway_lookup = mocker.patch("aiohttp.ClientSession._request")

    def publish_complete(*_args, **_kwargs):
        test_task_run.refresh_from_db()
        assert (
            test_task_run.state["compute_cost"]
            == get_task_run_cost(run_id=test_task_run.id, team_id=test_task_run.team_id).compute_cost
        )
        assert test_task_run.state["compute_cost"] > 0
        return True

    publish = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete",
        side_effect=publish_complete,
    )
    cleanup_sandbox_now(
        CleanupSandboxInput(
            sandbox_id="sandbox-123", run_id=str(test_task_run.id), complete_stream_on_cleanup=complete_stream
        ),
    )

    sandbox.destroy.assert_called_once_with()
    assert sandbox.stop_agent_server.call_count == int(complete_stream)
    assert publish.call_count == int(complete_stream)
    gateway_lookup.assert_not_called()
    accounting_session.refresh_from_db()
    assert accounting_session.ended_at is not None
    test_task_run.refresh_from_db()
    assert test_task_run.state["compute_cost"] > 0
    if uses_gateway:
        assert test_task_run.state["unprocessed_request_ids"] == ["pending-request"]
    else:
        assert get_task_run_cost(run_id=test_task_run.id, team_id=test_task_run.team_id).token_cost is None


@pytest.mark.django_db
def test_cleanup_sandbox_ignores_invalid_optional_run_id(activity_environment, mocker):
    sandbox = mocker.Mock(id="sandbox-123")
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)

    async_to_sync(activity_environment.run)(
        cleanup_sandbox,
        CleanupSandboxInput(sandbox_id="sandbox-123", run_id="not-a-uuid"),
    )

    sandbox.destroy.assert_called_once_with()


@pytest.mark.django_db
@pytest.mark.parametrize("current_sandbox", ["sandbox-123", "sandbox-replacement"])
@pytest.mark.parametrize("refresh_fails", [False, True])
def test_cleanup_sandbox_completes_stream_when_requested(
    mocker, test_task_run, egress_registration, current_sandbox, refresh_fails
):
    run_id = str(test_task_run.id)
    connection = {
        "sandbox_id": current_sandbox,
        "sandbox_url": "https://sandbox.example.com",
        "sandbox_connect_token": "fake-token",
        "sandbox_jwt_kid": "fake-key",
        "sandbox_backend": "modal",
    }
    accounting_state: dict[str, object] = {"unprocessed_request_ids": [], "token_cost": {}}
    test_task_run.state = {"other": "preserved", **connection, **accounting_state}
    test_task_run.save(update_fields=["state"])
    egress_registration.sandbox_id = current_sandbox
    egress_registration.save(update_fields=["sandbox_id"])
    if refresh_fails:
        mocker.patch(
            "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.refresh_task_run_cost",
            side_effect=OperationalError("unavailable"),
        )
    sandbox = mocker.Mock(id="sandbox-123")

    def destroy() -> None:
        egress_registration.refresh_from_db()
        assert egress_registration.revoked == (current_sandbox == "sandbox-123")

    sandbox.destroy.side_effect = destroy
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)
    publish_complete = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete"
    )

    cleanup_sandbox_now(
        CleanupSandboxInput(
            sandbox_id="sandbox-123",
            run_id=run_id,
            complete_stream_on_cleanup=True,
        ),
    )

    sandbox.execute.assert_not_called()
    sandbox.destroy.assert_called_once_with()
    publish_complete.assert_called_once_with(run_id, False, expected_generation="initial")
    egress_registration.refresh_from_db()
    assert (egress_registration.revoked_at is not None) == (current_sandbox == "sandbox-123")
    assert egress_registration.revoked_by == ("tasks-worker" if current_sandbox == "sandbox-123" else None)
    assert egress_registration.revocation_reason == ("sandbox_cleanup" if current_sandbox == "sandbox-123" else None)
    test_task_run.refresh_from_db()
    assert test_task_run.state == (
        {"other": "preserved", **accounting_state}
        | ({} if current_sandbox == "sandbox-123" else connection)
        | ({} if refresh_fails else {"compute_cost": None})
    )


@pytest.mark.django_db
def test_cleanup_sandbox_writes_real_completion_sentinel_when_requested(activity_environment, mocker):
    run_id = str(uuid.uuid4())
    stream_key = get_task_run_stream_key(run_id)
    sandbox = mocker.Mock(id="sandbox-123")
    mocker.patch.object(Sandbox, "get_by_id", return_value=sandbox)

    async def _read_stream_events():
        redis_stream = TaskRunRedisStream(stream_key)
        messages = await redis_stream._redis_client.xrange(stream_key)
        await redis_stream.delete_stream()
        return [message[b"data"] for _stream_id, message in messages]

    async_to_sync(activity_environment.run)(
        cleanup_sandbox,
        CleanupSandboxInput(
            sandbox_id="sandbox-123",
            run_id=run_id,
            complete_stream_on_cleanup=True,
        ),
    )

    assert async_to_sync(_read_stream_events)() == [b'{"type": "STREAM_STATUS", "status": "complete"}']


@pytest.mark.django_db
def test_cleanup_sandbox_completes_stream_when_sandbox_is_already_gone(activity_environment, mocker):
    run_id = str(uuid.uuid4())
    mocker.patch.object(
        Sandbox,
        "get_by_id",
        side_effect=SandboxNotFoundError(
            "Sandbox sandbox-123 not found",
            {"sandbox_id": "sandbox-123"},
            cause=RuntimeError("not found"),
        ),
    )
    publish_complete = mocker.patch(
        "products.tasks.backend.temporal.process_task.activities.cleanup_sandbox.publish_task_run_stream_complete"
    )

    async_to_sync(activity_environment.run)(
        cleanup_sandbox,
        CleanupSandboxInput(
            sandbox_id="sandbox-123",
            run_id=run_id,
            complete_stream_on_cleanup=True,
        ),
    )

    publish_complete.assert_called_once_with(run_id, False, expected_generation="initial")


@pytest.mark.skipif(
    not os.environ.get("MODAL_TOKEN_ID") or not os.environ.get("MODAL_TOKEN_SECRET"),
    reason="MODAL_TOKEN_ID and MODAL_TOKEN_SECRET environment variables not set",
)
class TestCleanupSandboxActivity:
    @pytest.mark.django_db
    def test_cleanup_sandbox_success(self, activity_environment, assert_sandbox_shutdown):
        test_tag = f"test-cleanup-{time.time()}"
        config = SandboxConfig(
            name=f"test-cleanup-sandbox-{time.time()}",
            template=SandboxTemplate.DEFAULT_BASE,
            metadata={"test_tag": test_tag},
        )

        sandbox = Sandbox.create(config)
        sandbox_id = sandbox.id

        existing_sandbox = Sandbox.get_by_id(sandbox_id)
        assert existing_sandbox.id == sandbox_id
        assert existing_sandbox.is_running()

        input_data = CleanupSandboxInput(sandbox_id=sandbox_id)

        async_to_sync(activity_environment.run)(cleanup_sandbox, input_data)

        assert_sandbox_shutdown(sandbox_id)

    @pytest.mark.django_db
    def test_cleanup_sandbox_not_found_does_not_raise(self, activity_environment):
        input_data = CleanupSandboxInput(sandbox_id="non-existent-sandbox-id")

        async_to_sync(activity_environment.run)(cleanup_sandbox, input_data)

    @pytest.mark.django_db
    def test_cleanup_sandbox_idempotency(self, activity_environment, assert_sandbox_shutdown):
        test_tag = f"test-cleanup-idempotent-{time.time()}"
        config = SandboxConfig(
            name=f"test-cleanup-idempotent-{time.time()}",
            template=SandboxTemplate.DEFAULT_BASE,
            metadata={"test_tag": test_tag},
        )

        sandbox = Sandbox.create(config)
        sandbox_id = sandbox.id

        assert Sandbox.get_by_id(sandbox_id).is_running()

        input_data = CleanupSandboxInput(sandbox_id=sandbox_id)

        async_to_sync(activity_environment.run)(cleanup_sandbox, input_data)

        assert_sandbox_shutdown(sandbox_id)

        async_to_sync(activity_environment.run)(cleanup_sandbox, input_data)

    @pytest.mark.django_db
    def test_cleanup_sandbox_during_execution(self, activity_environment, assert_sandbox_shutdown):
        test_tag = f"test-cleanup-during-exec-{time.time()}"
        config = SandboxConfig(
            name=f"test-cleanup-during-execution-{time.time()}",
            template=SandboxTemplate.DEFAULT_BASE,
            metadata={"test_tag": test_tag},
        )

        command = None
        output = None
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                try:
                    with Sandbox.create(config) as sandbox:
                        sandbox_id = sandbox.id
                        command = sandbox.execute_stream("echo started; exec sleep 30", timeout_seconds=60)
                        output = iter(command.iter_stdout())
                        assert executor.submit(next, output).result(timeout=10).strip() == "started"

                        assert Sandbox.get_by_id(sandbox_id).is_running()

                        input_data = CleanupSandboxInput(sandbox_id=sandbox_id)
                        async_to_sync(activity_environment.run)(cleanup_sandbox, input_data)

                        assert_sandbox_shutdown(sandbox_id)
                finally:
                    # Reap before joining the reader, even if sandbox destruction fails.
                    if command is not None:
                        # Modal removes the process handle when the sandbox shuts down.
                        with suppress(NotFoundError):
                            command.wait()
        finally:
            if output is not None:
                with suppress(NotFoundError):
                    for _ in output:
                        pass
