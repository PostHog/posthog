import logging
from dataclasses import dataclass
from uuid import UUID

from temporalio import activity

from posthog.temporal.common.utils import asyncify

from products.tasks.backend.exceptions import SandboxNotFoundError
from products.tasks.backend.logic.services.compute_settlement import settle_task_run_compute
from products.tasks.backend.logic.services.gateway_usage import refresh_task_run_cost
from products.tasks.backend.logic.services.sandbox import get_sandbox_class_for_sandbox_id
from products.tasks.backend.logic.services.sandbox_usage import (
    close_sandbox_session,
    measure_sandbox_billed_cpu_usage,
    measure_sandbox_cpu_usage,
)
from products.tasks.backend.logic.stream.redis_stream import (
    TASK_RUN_STREAM_INITIAL_GENERATION,
    publish_task_run_stream_complete,
)
from products.tasks.backend.metrics import observe_ended_run_tokens_revoked_at_cleanup
from products.tasks.backend.models import SandboxSession, TaskRun
from products.tasks.backend.redis import run_uses_dedicated_stream
from products.tasks.backend.run_token_fencing import FenceOutcome, fence_ended_runs, fence_run_without_workflow
from products.tasks.backend.temporal.metrics import increment_sandbox_exit_status, sandbox_runtime_label
from products.tasks.backend.temporal.observability import log_activity_execution
from products.tasks.backend.temporal.process_task.ai_gateway_token import revoke_scoped_token_hashes

logger = logging.getLogger(__name__)


@dataclass(frozen=False)
class CleanupSandboxInput:
    sandbox_id: str
    run_id: str | None = None
    complete_stream_on_cleanup: bool = False
    stop_agent_server_on_cleanup: bool = False
    raise_on_error: bool = False
    stream_generation: str | None = None


@dataclass(frozen=True)
class CompleteRunStreamInput:
    run_id: str
    stream_generation: str | None = None


def publish_run_stream_completion(run_id: str, *, stream_generation: str | None = None) -> None:
    state = TaskRun.objects.filter(id=run_id).values_list("state", flat=True).first()
    published = publish_task_run_stream_complete(
        run_id,
        run_uses_dedicated_stream(state),
        expected_generation=stream_generation or TASK_RUN_STREAM_INITIAL_GENERATION,
    )
    if not published:
        raise RuntimeError(f"Failed to complete task run stream {run_id}")


def revoke_ended_run_gateway_tokens(run_id: UUID, *, workflow_gone: bool = False) -> None:
    try:
        fenced_tokens = (
            fence_run_without_workflow(revoke_scoped_token_hashes, run_id)
            if workflow_gone
            else fence_ended_runs(revoke_scoped_token_hashes, run_id=run_id)
        )
        for fenced in fenced_tokens:
            if fenced.outcome == FenceOutcome.REVOKED:
                observe_ended_run_tokens_revoked_at_cleanup(profile=fenced.profile, count=fenced.count)
    except Exception:
        logger.warning("cleanup_sandbox_gateway_token_revoke_failed", extra={"run_id": str(run_id)}, exc_info=True)


def cleanup_sandbox_now(input: CleanupSandboxInput) -> None:
    strict_cleanup = input.complete_stream_on_cleanup or input.raise_on_error
    stream_completion_safe = False
    cpu_usage_usec = None
    billed_cpu_usage_usec = None
    cpu_usage_measured_at = None
    run_id: UUID | None = None
    cleanup_error: Exception | None = None
    if input.run_id:
        try:
            run_id = UUID(input.run_id)
        except ValueError:
            logger.warning(
                "cleanup_sandbox_gateway_accounting_lookup_failed", extra={"run_id": input.run_id}, exc_info=True
            )
    if run_id is not None:
        try:
            TaskRun.revoke_agent_egress_registrations(run_id, reason="sandbox_cleanup", sandbox_id=input.sandbox_id)
        except Exception as error:
            logger.warning(
                "cleanup_sandbox_egress_revocation_failed",
                extra={"run_id": str(run_id), "sandbox_id": input.sandbox_id},
                exc_info=True,
            )
            cleanup_error = error
    try:
        sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
    except SandboxNotFoundError:
        stream_completion_safe = True
        sandbox = None
    except Exception as error:
        logger.warning("cleanup_sandbox_get_by_id_failed", extra={"sandbox_id": input.sandbox_id}, exc_info=True)
        cleanup_error = error
        sandbox = None

    if sandbox is not None:
        if input.complete_stream_on_cleanup or input.stop_agent_server_on_cleanup:
            try:
                stop_result = sandbox.stop_agent_server()
                if stop_result.exit_code != 0:
                    logger.warning(
                        "cleanup_sandbox_agent_server_shutdown_timed_out",
                        extra={"sandbox_id": input.sandbox_id},
                    )
            except Exception:
                logger.warning(
                    "cleanup_sandbox_agent_server_shutdown_failed",
                    extra={"sandbox_id": input.sandbox_id},
                    exc_info=True,
                )

        try:
            exit_status = sandbox.exit_status()
            if exit_status is not None:
                session = (
                    SandboxSession.objects.unscoped().filter(sandbox_id=input.sandbox_id).only("vm_runtime").first()
                )
                runtime = sandbox_runtime_label(session.vm_runtime) if session is not None else "unknown"
                increment_sandbox_exit_status(exit_status, runtime)
        except Exception:
            logger.warning("cleanup_sandbox_exit_status_failed", extra={"sandbox_id": input.sandbox_id}, exc_info=True)

        cpu_usage_usec, cpu_usage_measured_at = measure_sandbox_cpu_usage(sandbox)
        billed_cpu_usage_usec = measure_sandbox_billed_cpu_usage(sandbox)

        try:
            sandbox.destroy()
            stream_completion_safe = True
        except Exception as error:
            logger.warning("cleanup_sandbox_destroy_failed", extra={"sandbox_id": input.sandbox_id}, exc_info=True)
            cleanup_error = error

    # Costs after failed cleanup are platform overhead, not task costs.
    close_sandbox_session(
        input.sandbox_id,
        reason=SandboxSession.EndedReason.CLEANUP,
        cpu_usage_usec=cpu_usage_usec,
        billed_cpu_usage_usec=billed_cpu_usage_usec,
        cpu_usage_measured_at=cpu_usage_measured_at,
    )

    accounting_run: TaskRun | None = None
    if run_id is not None:
        try:
            run = TaskRun.objects.filter(id=run_id).only("id", "team_id", "environment").first()
            if run is not None and run.environment == TaskRun.Environment.CLOUD:
                accounting_run = run
        except Exception:
            logger.warning(
                "cleanup_sandbox_gateway_accounting_lookup_failed", extra={"run_id": input.run_id}, exc_info=True
            )

    if accounting_run is not None:
        try:
            settle_task_run_compute(accounting_run.id, accounting_run.team_id)
        except Exception:
            logger.warning(
                "cleanup_sandbox_compute_settlement_failed",
                extra={"run_id": str(accounting_run.id)},
                exc_info=True,
            )
        try:
            refresh_task_run_cost(run_id=accounting_run.id, team_id=accounting_run.team_id)
        except Exception:
            logger.warning(
                "cleanup_sandbox_task_run_cost_refresh_failed",
                extra={"run_id": str(accounting_run.id)},
                exc_info=True,
            )
        revoke_ended_run_gateway_tokens(accounting_run.id)

    if cleanup_error is not None and strict_cleanup:
        raise cleanup_error

    if run_id is not None and stream_completion_safe and cleanup_error is None:
        try:
            TaskRun.clear_sandbox_connection_state_atomic(run_id, input.sandbox_id)
        except TaskRun.DoesNotExist:
            pass

    if input.complete_stream_on_cleanup and input.run_id and stream_completion_safe:
        try:
            publish_run_stream_completion(input.run_id, stream_generation=input.stream_generation)
        except Exception:
            logger.warning("cleanup_sandbox_stream_completion_failed", extra={"run_id": input.run_id}, exc_info=True)
            raise
        logger.info(
            "cleanup_sandbox_stream_completion_published",
            extra={"sandbox_id": input.sandbox_id, "run_id": input.run_id},
        )
    elif input.complete_stream_on_cleanup and input.run_id:
        logger.warning(
            "cleanup_sandbox_stream_completion_skipped",
            extra={"sandbox_id": input.sandbox_id, "run_id": input.run_id},
        )


@activity.defn
@asyncify
def cleanup_sandbox(input: CleanupSandboxInput) -> None:
    with log_activity_execution(
        "cleanup_sandbox",
        sandbox_id=input.sandbox_id,
    ):
        cleanup_sandbox_now(input)


@activity.defn
@asyncify
def complete_run_stream(input: CompleteRunStreamInput) -> None:
    with log_activity_execution("complete_run_stream", run_id=input.run_id):
        publish_run_stream_completion(input.run_id, stream_generation=input.stream_generation)
