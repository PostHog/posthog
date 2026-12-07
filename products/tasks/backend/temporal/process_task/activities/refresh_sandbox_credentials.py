import dataclasses
from dataclasses import dataclass, field

from temporalio import activity

from posthog.dataclasses import frozen
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.utils import asyncify, retry_on_db_connection_drop

from products.tasks.backend.exceptions import (
    CredentialUnavailableError,
    SandboxControlPlaneError,
    SandboxExecutionError,
    SandboxNotFoundError,
    SandboxNotRunningError,
)
from products.tasks.backend.logic.services.sandbox import SandboxBase, get_sandbox_class_for_sandbox_id
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import OwnershipVersion
from products.tasks.backend.temporal.metrics import increment_credential_refresh, increment_sandbox_wedge_probe
from products.tasks.backend.temporal.observability import log_activity_execution, track_event
from products.tasks.backend.temporal.process_task.sandbox_credentials import (
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    build_sandbox_credentials,
)

from .get_task_processing_context import TaskProcessingContext

logger = get_logger(__name__)

_SANDBOX_WEDGE_PROBE_COMMAND = """
printf 'memory_current='; cat /sys/fs/cgroup/memory.current 2>/dev/null || cat /sys/fs/cgroup/memory/memory.usage_in_bytes 2>/dev/null || printf 'unavailable\n'
printf 'memory_max='; cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null || printf 'unavailable\n'
printf 'oom_kill='; awk '$1 == "oom_kill" { print $2 }' /sys/fs/cgroup/memory.events 2>/dev/null || awk '$1 == "oom_kill" { print $2 }' /sys/fs/cgroup/memory/memory.oom_control 2>/dev/null || printf 'unavailable\n'
printf 'pids_current='; cat /sys/fs/cgroup/pids.current 2>/dev/null || cat /sys/fs/cgroup/pids/pids.current 2>/dev/null || printf 'unavailable\n'
printf 'pids_max='; cat /sys/fs/cgroup/pids.max 2>/dev/null || cat /sys/fs/cgroup/pids/pids.max 2>/dev/null || printf 'unavailable\n'
printf 'tmp_available_kb='; df -Pk /tmp 2>/dev/null | awk 'NR == 2 { print $4 }'
""".strip()


def _probe_value_as_int(probe: dict[str, str], key: str) -> int | None:
    try:
        return int(probe[key])
    except (KeyError, ValueError):
        return None


def _sandbox_wedge_verdict(probe: dict[str, str]) -> str:
    pids_current = _probe_value_as_int(probe, "pids_current")
    pids_max = _probe_value_as_int(probe, "pids_max")
    if pids_current is not None and pids_max is not None and pids_current >= pids_max:
        return "pids_exhausted"
    tmp_available_kb = _probe_value_as_int(probe, "tmp_available_kb")
    if tmp_available_kb is not None and tmp_available_kb <= 0:
        return "disk_full"
    if (_probe_value_as_int(probe, "oom_kill") or 0) > 0:
        return "oom_seen"
    return "unknown"


def _probe_sandbox_wedge(sandbox: SandboxBase) -> tuple[str, dict[str, str]]:
    try:
        result = sandbox.execute(_SANDBOX_WEDGE_PROBE_COMMAND, timeout_seconds=10)
    except Exception as error:
        return "unknown", {"probe_error": str(error)}
    probe = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    probe["exit_code"] = str(result.exit_code)
    if result.stderr:
        probe["stderr"] = result.stderr
    return _sandbox_wedge_verdict(probe), probe


def _with_live_credential_state(ctx: TaskProcessingContext) -> TaskProcessingContext:
    """Re-read the run state keys that name whose credentials this refresh should mint.

    Both move while the run is alive — authorship when its creator connects GitHub, the actor
    on every Slack turn — while `ctx.state` is a snapshot from workflow start, so reading
    either from there mints the wrong person's credentials.
    """
    persisted, api_access = (
        TaskRun.objects.filter(id=ctx.run_id, team_id=ctx.team_id)
        .values_list("state", "github_api_read_access")
        .first()
    ) or ({}, None)
    persisted = persisted or {}
    live = {key: persisted[key] for key in ("pr_authorship_mode", "slack_actor_user_id") if key in persisted}
    return dataclasses.replace(
        ctx,
        github_api_read_access_requested=ctx.github_api_read_access_requested or api_access is not None,
        state={
            **(ctx.state or {}),
            **live,
            "agent_egress_probe": persisted.get("agent_egress_probe"),
            "agent_egress_git_reads": ctx.agent_egress_git_reads
            or (ctx.state or {}).get("agent_egress_git_reads")
            or persisted.get("agent_egress_git_reads"),
        },
    )


@dataclass
class RefreshSandboxCredentialsInput:
    context: TaskProcessingContext
    sandbox_id: str
    exclude_kinds: list[str] = field(default_factory=list)


@frozen
class RefreshSandboxCredentialsOutput:
    # Seconds the workflow should wait before refreshing again — derived from the
    # shortest-lived credential so the loop tracks the tightest TTL.
    next_refresh_seconds: float
    refreshed_kinds: list[str]
    # Sandbox is gone/stopped and won't refresh again — the loop should stop, not keep skipping.
    sandbox_gone: bool = False
    orphaned_kinds: list[str] = field(default_factory=list)
    no_credentials_left: bool = False
    # Task rows were hard-deleted mid-run (team deletion cascade); the loop should stop.
    # A flag rather than an error so old histories (which decode the missing field as
    # False) replay unchanged, per the workflow-versioning rules.
    task_gone: bool = False
    sandbox_exit_reason: str | None = None


@activity.defn
@asyncify
def refresh_sandbox_credentials(input: RefreshSandboxCredentialsInput) -> RefreshSandboxCredentialsOutput:
    """Re-inject fresh credentials into a still-running sandbox.

    Best-effort per credential: a single credential failing (e.g. a transient
    token-mint error) is logged and skipped rather than failing the run, since
    the sandbox may still be doing useful non-git work. The returned interval
    drives the workflow's refresh cadence.
    """
    ctx = input.context

    with log_activity_execution(
        "refresh_sandbox_credentials",
        sandbox_id=input.sandbox_id,
        **ctx.to_log_context(),
    ):
        try:
            # The early connect-time read goes through retry_on_db_connection_drop: the
            # long-lived worker pools connections via pgbouncer, so a pool recycle / failover
            # / transient DNS blip can leave a stale pooled connection that raises
            # OperationalError on first use. Retrying once on a fresh connection keeps a
            # transient blip from escaping as error-tracking noise (Temporal still retries
            # the activity if the DB is genuinely degraded).
            task = retry_on_db_connection_drop(
                lambda: Task.objects.select_related("created_by", "github_user_integration").get(id=ctx.task_id)
            )
            context_ownership_version = OwnershipVersion.raw(ctx.state)
            if context_ownership_version != task.ownership_version:
                logger.info(
                    "sandbox_credentials_refresh_stopped_ownership_changed",
                    sandbox_id=input.sandbox_id,
                    run_id=ctx.run_id,
                    task_id=ctx.task_id,
                )
                return RefreshSandboxCredentialsOutput(
                    next_refresh_seconds=DEFAULT_REFRESH_INTERVAL_SECONDS,
                    refreshed_kinds=[],
                    no_credentials_left=True,
                )
            ctx = _with_live_credential_state(ctx)
        except Task.DoesNotExist:
            logger.info(
                "sandbox_credentials_refresh_stopped_task_gone",
                sandbox_id=input.sandbox_id,
                run_id=ctx.run_id,
                task_id=ctx.task_id,
            )
            return RefreshSandboxCredentialsOutput(
                next_refresh_seconds=DEFAULT_REFRESH_INTERVAL_SECONDS, refreshed_kinds=[], task_gone=True
            )

        refreshed_kinds: list[str] = []
        orphaned_kinds: list[str] = []
        next_refresh = DEFAULT_REFRESH_INTERVAL_SECONDS
        intervals: list[float] = []
        credentials = [c for c in build_sandbox_credentials(ctx) if c.kind not in input.exclude_kinds]

        try:
            sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
        except SandboxNotFoundError:
            # Reaped by Modal — gone for good, signal the loop to stop.
            for credential in credentials:
                increment_credential_refresh(credential.kind, "skipped")
            logger.info(
                "sandbox_credentials_refresh_stopped_sandbox_gone",
                sandbox_id=input.sandbox_id,
                run_id=ctx.run_id,
            )
            return RefreshSandboxCredentialsOutput(
                next_refresh_seconds=next_refresh, refreshed_kinds=[], sandbox_gone=True
            )

        if not sandbox.is_running():
            for credential in credentials:
                increment_credential_refresh(credential.kind, "skipped")
            sandbox_exit_reason = sandbox.exit_reason()
            logger.info(
                "sandbox_credentials_refresh_stopped_not_running",
                sandbox_id=input.sandbox_id,
                run_id=ctx.run_id,
                sandbox_exit_reason=sandbox_exit_reason,
            )
            return RefreshSandboxCredentialsOutput(
                next_refresh_seconds=next_refresh,
                refreshed_kinds=[],
                sandbox_gone=True,
                sandbox_exit_reason=sandbox_exit_reason,
            )

        if not credentials:
            logger.info(
                "sandbox_credentials_refresh_nothing_left",
                sandbox_id=input.sandbox_id,
                run_id=ctx.run_id,
                exclude_kinds=input.exclude_kinds,
            )
            return RefreshSandboxCredentialsOutput(
                next_refresh_seconds=next_refresh, refreshed_kinds=[], no_credentials_left=True
            )

        sandbox_gone = False
        sandbox_exit_reason = None
        for index, credential in enumerate(credentials):
            try:
                outcome = credential.refresh(sandbox, ctx, task)
            except SandboxNotRunningError:
                sandbox_exit_reason = sandbox.exit_reason()
                logger.info(
                    "sandbox_credentials_refresh_stopped_not_running",
                    sandbox_id=input.sandbox_id,
                    run_id=ctx.run_id,
                    sandbox_exit_reason=sandbox_exit_reason,
                )
                for skipped in credentials[index:]:
                    increment_credential_refresh(skipped.kind, "skipped")
                sandbox_gone = True
                break
            except CredentialUnavailableError:
                logger.warning(
                    "sandbox_credential_refresh_orphaned",
                    kind=credential.kind,
                    sandbox_id=input.sandbox_id,
                    run_id=ctx.run_id,
                    exc_info=True,
                )
                increment_credential_refresh(credential.kind, "orphaned")
                orphaned_kinds.append(credential.kind)
                continue
            except SandboxControlPlaneError:
                raise
            except SandboxExecutionError as error:
                if "path" in error.context and ctx.sandbox_backend == "modal":
                    verdict, probe = _probe_sandbox_wedge(sandbox)
                    write_stage = str(error.context.get("write_stage", "unknown"))
                    logger.warning(
                        "sandbox_wedge_probe",
                        kind=credential.kind,
                        sandbox_id=input.sandbox_id,
                        run_id=ctx.run_id,
                        verdict=verdict,
                        write_stage=write_stage,
                        probe=probe,
                    )
                    increment_sandbox_wedge_probe(verdict, write_stage)
                logger.warning(
                    "sandbox_credential_refresh_failed",
                    kind=credential.kind,
                    sandbox_id=input.sandbox_id,
                    run_id=ctx.run_id,
                    exc_info=True,
                )
                increment_credential_refresh(credential.kind, "failed")
                continue
            except Exception:
                logger.warning(
                    "sandbox_credential_refresh_failed",
                    kind=credential.kind,
                    sandbox_id=input.sandbox_id,
                    run_id=ctx.run_id,
                    exc_info=True,
                )
                increment_credential_refresh(credential.kind, "failed")
                continue
            increment_credential_refresh(credential.kind, "refreshed" if outcome.refreshed else "skipped")
            intervals.append(outcome.next_refresh_seconds)
            if outcome.refreshed:
                refreshed_kinds.append(outcome.kind)

        if intervals:
            next_refresh = min(intervals)

        logger.info(
            "sandbox_credentials_refreshed",
            run_id=ctx.run_id,
            sandbox_id=input.sandbox_id,
            refreshed_kinds=refreshed_kinds,
            orphaned_kinds=orphaned_kinds,
            next_refresh_seconds=next_refresh,
        )

        track_event(
            "sandbox_credentials_refreshed",
            distinct_id=ctx.distinct_id,
            properties={
                "run_id": ctx.run_id,
                "task_id": ctx.task_id,
                "sandbox_id": input.sandbox_id,
                "repository": ctx.repository,
                "refreshed_kinds": refreshed_kinds,
                "next_refresh_seconds": next_refresh,
            },
            groups={"organization": ctx.organization_id, "project": ctx.team_uuid},
        )

        return RefreshSandboxCredentialsOutput(
            next_refresh_seconds=next_refresh,
            refreshed_kinds=refreshed_kinds,
            sandbox_gone=sandbox_gone,
            orphaned_kinds=orphaned_kinds,
            no_credentials_left=len(orphaned_kinds) == len(credentials),
            sandbox_exit_reason=sandbox_exit_reason,
        )
