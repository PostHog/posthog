from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone

from pydantic import ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.dataclasses import frozen
from posthog.temporal.common.errors import NonReportableApplicationError
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.utils import asyncify

from products.tasks.backend.logic.services.agent_egress import AGENT_EGRESS_LEASE_DURATION, AgentEgressRegistry
from products.tasks.backend.logic.services.agent_egress_enrollment import AgentEgressRunConfig
from products.tasks.backend.logic.services.agent_egress_git import GitGrantUnavailable
from products.tasks.backend.logic.services.agent_egress_git_worker import publish_agent_egress_git_grant
from products.tasks.backend.logic.services.agent_egress_github import (
    GitHubApiReadAccess,
    GitHubGrantUnavailable,
    github_api_read_access,
    github_api_read_grant_ready,
)
from products.tasks.backend.logic.services.agent_egress_github_worker import publish_agent_egress_github_grant
from products.tasks.backend.logic.services.agent_egress_lifecycle import (
    AgentEgressExecution,
    AgentEgressLifecycle,
    AgentEgressOwnershipConflict,
    AgentEgressRunEnded,
)
from products.tasks.backend.logic.services.agent_egress_probe import AgentEgressProbeConfig
from products.tasks.backend.models import TaskRun


@frozen
class AgentEgressProbeInput:
    config_path: str
    team_id: int
    run_id: str
    sandbox_id: str | None = None
    enrollment: bool = False
    sandbox_expires_at: float | None = None


@frozen
class AgentEgressExecutionInput:
    probe: AgentEgressProbeInput
    execution_id: str
    provisioning_deadline: float | None = None


@frozen
class AgentEgressPrepared:
    sandbox_id: str
    duration_seconds: int
    enrollment_expires_at: float | None = None
    publish_git_read_grant: bool = False
    publish_github_api_read_grant: bool = False


@frozen
class AgentEgressCleanupInput:
    execution: AgentEgressExecutionInput
    sandbox_id: str | None
    reason: Literal["completed", "cancelled", "failed"]


@contextmanager
def lifecycle(input: AgentEgressExecutionInput, *, cleanup: bool = False) -> Iterator[AgentEgressLifecycle]:
    if input.probe.enrollment:
        if input.probe.sandbox_id is None:
            raise ValueError("Agent egress enrollment requires a provisioned sandbox")
        config: AgentEgressProbeConfig = AgentEgressRunConfig.for_run(
            team_id=input.probe.team_id, run_id=UUID(input.probe.run_id), sandbox_id=input.probe.sandbox_id
        )
    else:
        config = AgentEgressProbeConfig.load(Path(input.probe.config_path), cleanup=cleanup)
    if config.team_id != input.probe.team_id or config.run_id != UUID(input.probe.run_id):
        raise ValueError("The worker configuration belongs to another run")
    config = config.model_copy(update={"sandbox_id": input.probe.sandbox_id})
    session = AgentEgressLifecycle(
        config,
        execution_id=UUID(input.execution_id),
        workflow_run_id=activity.info().workflow_run_id or "",
        provisioning_deadline=input.provisioning_deadline,
        sandbox_expires_at=input.probe.sandbox_expires_at,
    )
    try:
        yield session
    except AgentEgressRunEnded as error:
        raise ApplicationError(str(error), error.status, type="AgentEgressRunEnded", non_retryable=True) from error
    except AgentEgressOwnershipConflict as error:
        raise ApplicationError(
            str(error), type="AgentEgressOwnershipConflict", next_retry_delay=AGENT_EGRESS_LEASE_DURATION
        ) from error


@asyncify
def _prepare(input: AgentEgressExecutionInput) -> AgentEgressPrepared:
    with lifecycle(input) as session:
        sandbox_id = session.prepare()
        return AgentEgressPrepared(
            sandbox_id=sandbox_id,
            duration_seconds=session.config.duration_seconds,
            enrollment_expires_at=session.enrollment_expires_at,
            publish_git_read_grant=isinstance(session.config, AgentEgressRunConfig)
            and session.config.publish_git_read_grant,
            publish_github_api_read_grant=isinstance(session.config, AgentEgressRunConfig)
            and TaskRun.objects.filter(id=session.config.run_id, team_id=session.config.team_id)
            .values_list("github_api_read_access", flat=True)
            .first()
            is not None,
        )


@asyncify
def _initialize_git_grant(input: AgentEgressExecutionInput) -> None:
    with lifecycle(input) as session:
        api_read_access_requested = (
            TaskRun.objects.filter(id=session.config.run_id, team_id=session.config.team_id)
            .values_list("github_api_read_access", flat=True)
            .first()
            is not None
        )
        if isinstance(session.config, AgentEgressRunConfig) and (
            session.config.publish_git_read_grant or api_read_access_requested
        ):
            if input.probe.sandbox_id is None:
                raise ValueError("Git grant publication requires a provisioned sandbox")
            try:
                if session.config.publish_git_read_grant:
                    publish_agent_egress_git_grant(
                        team_id=session.config.team_id,
                        run_id=session.config.run_id,
                        execution_id=session.execution_id,
                        sandbox_id=input.probe.sandbox_id,
                        initialize=True,
                    )
                if api_read_access_requested:
                    api_grant_published = publish_agent_egress_github_grant(
                        team_id=session.config.team_id,
                        run_id=str(session.config.run_id),
                        execution_id=str(session.execution_id),
                        sandbox_id=input.probe.sandbox_id,
                        initialize=True,
                    )
                    if api_grant_published:
                        session.mark_github_api_read_grant_published()
                        if getattr(session.config, "route_github_api_reads", False):
                            try:
                                session.configure_github_api_reads()
                            except GitHubGrantUnavailable:
                                raise GitGrantUnavailable("GitHub API helper configuration unavailable") from None
                session.configure_git_read()
            except DatabaseError:
                raise GitGrantUnavailable("Git grant storage unavailable") from None
            except GitHubGrantUnavailable:
                raise GitGrantUnavailable("GitHub API credential publication unavailable") from None


@activity.defn
async def initialize_agent_egress_git_grant(input: AgentEgressExecutionInput) -> None:
    async with Heartbeater(factor=5):
        await _initialize_git_grant(input)


@activity.defn
@asyncify
def await_agent_egress_git(input: AgentEgressProbeInput) -> None:
    run = TaskRun.objects.get(id=input.run_id, team_id=input.team_id)
    if run.is_terminal or (run.state or {}).get("cancel_requested_at"):
        raise ValueError("The task run has ended")
    if (run.state or {}).get("agent_egress_git_reads") is not True or (run.state or {}).get(
        "sandbox_id"
    ) != input.sandbox_id:
        raise ValueError("Git routing belongs to another sandbox")
    raw = (run.state or {}).get("agent_egress_probe")
    if not raw:
        raise NonReportableApplicationError("Git egress enrollment is not ready", type="GitGrantUnavailable")
    state = AgentEgressExecution.model_validate(raw)
    if state.closed or state.expires_at <= timezone.now().timestamp():
        raise ValueError("Git egress enrollment has ended")
    if state.sandbox_id is None:
        raise NonReportableApplicationError("Git egress relay is not ready", type="GitGrantUnavailable")
    if state.sandbox_id != input.sandbox_id:
        raise ValueError("Git routing belongs to another sandbox")
    if not state.git_read_configured:
        raise NonReportableApplicationError("Git egress route is not ready", type="GitGrantUnavailable")
    if (
        AgentEgressRegistry(region=settings.AGENT_EGRESS_REGION).lookup(
            team_id=input.team_id, run_id=UUID(input.run_id), execution_id=state.execution_id
        )
        is None
    ):
        raise ValueError("Git egress authority is no longer active")


def _has_usable_github_api_read_access(run: TaskRun) -> bool:
    if run.github_api_read_access is None:
        return False
    try:
        declared_access = GitHubApiReadAccess.model_validate(run.github_api_read_access)
    except ValidationError:
        raise NonReportableApplicationError(
            "GitHub API egress scope is invalid", type="GitHubGrantUnavailable"
        ) from None
    if not declared_access.repositories:
        return False
    access = github_api_read_access(run)
    if not access.repositories:
        raise NonReportableApplicationError("GitHub API egress authority is unavailable", type="GitHubGrantUnavailable")
    return True


def _await_agent_egress_github_api_ready(input: AgentEgressProbeInput) -> AgentEgressExecution | None:
    run = TaskRun.objects.select_related("task").get(id=input.run_id, team_id=input.team_id)
    if run.is_terminal or (run.state or {}).get("cancel_requested_at"):
        raise ValueError("The task run has ended")
    if (run.state or {}).get("sandbox_id") != input.sandbox_id:
        raise ValueError("GitHub API egress belongs to another sandbox")
    if not _has_usable_github_api_read_access(run):
        return None
    raw = (run.state or {}).get("agent_egress_probe")
    if not raw:
        raise NonReportableApplicationError("GitHub API egress enrollment is not ready", type="GitHubGrantUnavailable")
    state = AgentEgressExecution.model_validate(raw)
    if state.closed or state.expires_at <= timezone.now().timestamp():
        raise ValueError("GitHub API egress enrollment has ended")
    if state.sandbox_id != input.sandbox_id:
        raise ValueError("GitHub API egress authority is no longer active")
    if (
        AgentEgressRegistry(region=settings.AGENT_EGRESS_REGION).lookup(
            team_id=input.team_id, run_id=UUID(input.run_id), execution_id=state.execution_id
        )
        is None
    ):
        raise ValueError("GitHub API egress authority is no longer active")
    if not github_api_read_grant_ready(run, execution_id=state.execution_id, region=settings.AGENT_EGRESS_REGION):
        raise NonReportableApplicationError("GitHub API egress grant is not ready", type="GitHubGrantUnavailable")
    return state


@activity.defn
@asyncify
def await_agent_egress_github_api(input: AgentEgressProbeInput) -> None:
    _await_agent_egress_github_api_ready(input)


@activity.defn
@asyncify
def await_agent_egress_github_api_helper(input: AgentEgressProbeInput) -> None:
    state = _await_agent_egress_github_api_ready(input)
    if state is None:
        return
    if not state.github_api_read_helper_configured:
        raise NonReportableApplicationError("GitHub API helper is not ready", type="GitHubGrantUnavailable")


@activity.defn
async def prepare_agent_egress(input: AgentEgressExecutionInput) -> AgentEgressPrepared:
    async with Heartbeater(factor=5):
        return await _prepare(input)


@activity.defn
@asyncify
def renew_agent_egress(input: AgentEgressExecutionInput) -> None:
    with lifecycle(input) as session:
        session.renew()


@asyncify
def _probe(input: AgentEgressExecutionInput) -> dict[int, int]:
    with lifecycle(input) as session:
        return session.probe()


@activity.defn
async def probe_agent_egress(input: AgentEgressExecutionInput) -> dict[int, int]:
    async with Heartbeater(factor=5):
        return await _probe(input)


@activity.defn
@asyncify
def cleanup_agent_egress(input: AgentEgressCleanupInput) -> None:
    execution = input.execution
    AgentEgressLifecycle.close_execution(
        team_id=execution.probe.team_id,
        run_id=UUID(execution.probe.run_id),
        execution_id=UUID(execution.execution_id),
        workflow_run_id=activity.info().workflow_run_id or "",
        provisioning_deadline=execution.provisioning_deadline,
        sandbox_id=execution.probe.sandbox_id or input.sandbox_id,
        owns_sandbox=execution.probe.sandbox_id is None,
        reason=input.reason,
    )
