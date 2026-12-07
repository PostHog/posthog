import json
import time
import shlex
import threading
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from django.conf import settings
from django.db import connection, transaction

import posthoganalytics
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.integrations import IntegrationManager
from posthog.models.integration import GitHubIntegration
from posthog.models.user_integration import UserGitHubIntegration, UserIntegration
from posthog.temporal.common.activity_context import current_activity_attempt
from posthog.temporal.common.db_errors import is_transient_db_error
from posthog.temporal.common.logger import get_logger
from posthog.temporal.common.utils import asyncify, retry_on_db_connection_drop
from posthog.temporal.oauth import PosthogMcpScopes

from products.mcp_store.backend.facade.contracts import UnmountedInstallation
from products.tasks.backend.agent_run_policy import task_agent_run_policy
from products.tasks.backend.constants import DEV_STACK_IMAGE_NAME, SUBSCRIPTION_PLAN_NAMES
from products.tasks.backend.exceptions import (
    AgentStartupActionRequiredError,
    OAuthTokenError,
    ProcessTaskError,
    ProcessTaskFatalError,
    SandboxControlPlaneError,
    SandboxExecutionError,
    SandboxMissingRepositoryError,
)
from products.tasks.backend.facade.contracts import AgentStartupFailure
from products.tasks.backend.logic.services.agentsh import enforced_egress_domains
from products.tasks.backend.logic.services.connection_token import (
    create_codex_subscription_run_token,
    create_sandbox_event_ingest_token,
)
from products.tasks.backend.logic.services.launch_preparation_metrics import launch_preparation_metric_context
from products.tasks.backend.logic.services.modal_sandbox import ModalSandbox
from products.tasks.backend.logic.services.sandbox import (
    CLAUDE_CREDENTIAL_UNAVAILABLE_MESSAGE,
    CODEX_CREDENTIAL_UNAVAILABLE_MESSAGE,
    REPO_READY_FILE,
    SUBSCRIPTION_CLI_FLAGS,
    SandboxBase,
    get_sandbox_class_for_sandbox_id,
    sandbox_repo_path,
)
from products.tasks.backend.logic.services.startup_failure import AgentServerStartupError
from products.tasks.backend.logic.stream.redis_stream import release_task_run_milestone_claims
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.redis import run_uses_dedicated_stream
from products.tasks.backend.temporal.metrics import (
    StepTimer,
    increment_agent_server_readiness_retry,
    record_agent_server_boot_phases_ms,
    record_agent_server_session_init_ms,
    record_agent_server_step_ms,
    record_boot_total_ms,
    record_network_enforcement,
    sandbox_runtime_label,
)
from products.tasks.backend.temporal.oauth import create_oauth_access_token_for_run
from products.tasks.backend.temporal.observability import (
    emit_agent_log,
    log_activity_execution,
    log_with_activity_context,
)
from products.tasks.backend.temporal.process_task.ai_gateway_token import resolve_sandbox_ai_product
from products.tasks.backend.temporal.process_task.organization import guard_organization_execution
from products.tasks.backend.temporal.process_task.utils import (
    McpServerConfig,
    format_allowed_domains_for_log,
    get_imported_mcp_server_configs,
    get_relayed_mcp_server_names,
    get_sandbox_ph_mcp_configs,
    get_task_run_credential_user,
    get_user_mcp_server_configs,
    include_personal_mcp_for_task,
    loop_mcp_installation_allowlist,
    mark_sandbox_mcp_session,
    mcp_exclude_tools_for_task,
    posthog_code_keeps_bundled_skills,
    unmounted_mcp_installations_log_fields,
    unmounted_mcp_installations_notice,
)

from .get_task_processing_context import TaskProcessingContext

logger = get_logger(__name__)


PROTECTED_BASE_BRANCH_JOIN_TIMEOUT_SECONDS = 30.0


def _emit_agentsh_log_tail(ctx: TaskProcessingContext, sandbox: SandboxBase) -> None:
    try:
        result = sandbox.execute("tail -n 20 /var/log/agentsh/agentsh.log 2>/dev/null || true", timeout_seconds=5)
    except Exception:
        logger.exception("Failed to fetch agentsh log tail", task_id=ctx.task_id, run_id=ctx.run_id)
        return

    log_tail = result.stdout.strip()
    if log_tail:
        emit_agent_log(ctx.run_id, "debug", f"agentsh log tail:\n{log_tail}")


def _emit_agent_server_log_tail(ctx: TaskProcessingContext, sandbox: SandboxBase) -> None:
    try:
        result = sandbox.execute("tail -n 40 /tmp/agent-server.log 2>/dev/null || true", timeout_seconds=5)
    except Exception:
        logger.exception("Failed to fetch agent-server log tail", task_id=ctx.task_id, run_id=ctx.run_id)
        return

    log_tail = result.stdout.strip()
    if log_tail:
        emit_agent_log(ctx.run_id, "debug", f"agent-server log tail:\n{log_tail}")
    else:
        emit_agent_log(
            ctx.run_id,
            "debug",
            "agent-server log tail: empty. The agent-server wrote nothing to /tmp/agent-server.log.",
        )


def _resolve_protected_base_branch(ctx: TaskProcessingContext) -> str | None:
    """The run's base branch, passed to the agent-server as --baseBranch.

    The agent-server derives four things from it: the branch signed writes refuse, the `gh pr create`
    base, the `git_signed_rewrite` rebase target, and the `git_signed_merge` source. So an unknown base
    must stay unset rather than fall back to a guess.

    The working branch is usually the base the run started from, but a resume carries forward the head
    branch its predecessor pushed, and pinning a head branch refuses every signed write to the branch
    the run exists to update. When the working branch heads an open PR, its own base is the answer. A
    repo-less run cannot be checked and declares no base either, so it pins nothing and the
    agent-server falls back to the remote default branch.
    """
    branch = ctx.branch
    if not branch or not ctx.repository:
        return None

    if not ctx.has_github_credentials:
        return branch

    # A stacked run starts on the head branch of the pull request it builds on, and that branch is
    # its PR base. Only the exact branch the run was created for counts, so a resume that moved to
    # the run's own head branch takes the lookup below.
    if (ctx.state or {}).get("stack_base_branch") == branch:
        return branch

    try:
        integration: GitHubIntegration | UserGitHubIntegration
        if ctx.github_integration_id:
            integration = GitHubIntegration(
                IntegrationManager.github.oauth.get(ctx.team_id, ctx.github_integration_id),
                source="tasks_sandbox",
                priority=Priority.CRITICAL,
            )
            if integration.access_token_expired():
                integration.refresh_access_token()
        else:
            integration = UserGitHubIntegration(
                UserIntegration.objects.get(id=str(ctx.github_user_integration_id)),
                source="tasks_sandbox",
                priority=Priority.CRITICAL,
            )
        pr_base = integration.get_open_pr_base_for_head(ctx.repository, branch)
    except Exception:
        logger.warning("resolve_protected_base_branch_failed", task_id=ctx.task_id, run_id=ctx.run_id, exc_info=True)
        return branch

    if pr_base and pr_base != branch:
        log_with_activity_context(
            f"Working branch '{branch}' heads an open PR; protecting its base '{pr_base}' so commits to "
            f"'{branch}' are allowed",
            run_id=ctx.run_id,
        )
        return pr_base
    return branch


@StepTimer("repository_directory_check")
def _ensure_repository_on_disk(ctx: TaskProcessingContext, sandbox: SandboxBase) -> None:
    """Fail fast when the repository the agent-server will use as its cwd was never materialized.

    A run can reach this point without a clone: no snapshot restored and no usable GitHub
    credentials (``will_clone`` is false in the workflow). The agent-server then boots against a
    missing working directory, every ACP ``session/new`` fails, and the health wait times out —
    repeated 5-minute attempts surfacing as a misleading "Failed to start agent server". Check
    the directory upfront and fail non-retryably with the actual reason instead.
    """
    if not ctx.repositories:
        return
    for index, repository in enumerate(ctx.repositories):
        repo_path = sandbox_repo_path(repository)
        if index == 0:
            probe = f"test -e {shlex.quote(f'{repo_path}/.git')}"
        else:
            probe = f"test -d {shlex.quote(repo_path)}"
        result = sandbox.execute(probe, timeout_seconds=10)
        if result.exit_code != 0:
            raise SandboxMissingRepositoryError(
                f"Repository {repository} has no checkout in the sandbox at {repo_path} (no snapshot "
                "restored, no usable GitHub credentials, or the clone failed)",
                {
                    "task_id": ctx.task_id,
                    "run_id": ctx.run_id,
                    "sandbox_id": sandbox.id,
                    "repository": repository,
                    "repo_path": repo_path,
                    "github_integration_id": ctx.github_integration_id,
                    "github_user_integration_id": ctx.github_user_integration_id,
                },
                cause=RuntimeError(f"missing repository directory {repo_path}"),
            )


def _has_agent_shadow_launch_marker(ctx: TaskProcessingContext, sandbox: SandboxBase) -> bool:
    try:
        result = sandbox.execute(
            f'test "$(head -c 128 /tmp/agent-shadow-launched 2>/dev/null || true)" = {shlex.quote(ctx.run_id)}',
            timeout_seconds=10,
        )
    except Exception:
        logger.exception("agent_shadow_launch_marker_read_failed", run_id=ctx.run_id, sandbox_id=sandbox.id)
        return False
    return result.exit_code == 0


def _launch_agent_shadow(ctx: TaskProcessingContext, sandbox: SandboxBase) -> bool:
    if sandbox.config.snapshot_restored and sandbox.config.resume_snapshot_external_id is None:
        return False
    if current_activity_attempt() > 1 and _has_agent_shadow_launch_marker(ctx, sandbox):
        return True
    if not ctx.agent_shadow_enabled:
        return False
    quoted_run_id = shlex.quote(ctx.run_id)
    command = (
        f'if test "$(cat /tmp/agent-shadow-launched 2>/dev/null)" = {quoted_run_id}; then exit 0; fi; '
        "test -x /usr/local/bin/agent-shadow || exit 1; "
        "/usr/bin/env -i /usr/bin/setsid /usr/local/bin/agent-shadow "
        f"--boot-id {quoted_run_id} --health-url {shlex.quote(sandbox.agent_server_health_url())} "
        "--timeout 6m "
        "> /tmp/agent-shadow.json 2> /tmp/agent-shadow.log < /dev/null & "
        f"printf %s {quoted_run_id} > /tmp/agent-shadow-launched"
    )
    try:
        result = sandbox.execute(command, timeout_seconds=10)
    except Exception:
        logger.exception("agent_shadow_launch_failed", run_id=ctx.run_id, sandbox_id=sandbox.id)
        return False
    if result.exit_code != 0:
        logger.warning(
            "agent_shadow_launch_failed",
            run_id=ctx.run_id,
            sandbox_id=sandbox.id,
            exit_code=result.exit_code,
        )
        return False
    return True


def _read_agent_shadow_result(sandbox: SandboxBase, run_id: str) -> dict[str, str | bool | int]:
    process = f"[a]gent-shadow --boot-id {run_id}"
    quoted_run_id = shlex.quote(run_id)
    try:
        result = sandbox.execute(
            "marker=$(head -c 128 /tmp/agent-shadow-launched 2>/dev/null || true); "
            "printf '%s\\n' \"$marker\"; "
            f'if test "$marker" = {quoted_run_id}; then '
            f'i=0; while pgrep -f -- {shlex.quote(process)} >/dev/null && test "$i" -lt 20; do '
            "sleep 0.1; i=$((i + 1)); done; "
            f"if pgrep -f -- {shlex.quote(process)} >/dev/null; then printf 'timed_out\\n'; "
            "elif test -s /tmp/agent-shadow.json; then tail -c 65536 /tmp/agent-shadow.json; "
            "else printf 'no_output\\n'; tail -c 2048 /tmp/agent-shadow.log 2>/dev/null || true; fi; fi",
            timeout_seconds=5,
        )
    except Exception:
        logger.exception("agent_shadow_result_read_failed", run_id=run_id, sandbox_id=sandbox.id)
        return {}
    lines = result.stdout.splitlines()
    if not lines or lines[0] != run_id:
        return {}
    observation: dict[str, str | bool | int] = {"launched": True}
    if len(lines) == 1:
        return observation
    if lines[1] == "timed_out":
        observation["timed_out"] = True
        if len(lines) == 2:
            return observation
    elif lines[1] == "no_output":
        observation["failure_class"] = "no_output"
        logger.warning(
            "agent_shadow_no_output",
            run_id=run_id,
            sandbox_id=sandbox.id,
            stderr_tail="\n".join(lines[2:])[:2048],
        )
        return observation
    try:
        payload = json.loads(lines[-1])
    except (TypeError, json.JSONDecodeError):
        return observation
    if not isinstance(payload, dict):
        return observation
    if payload.get("contractVersion") != 1 or payload.get("bootId") != run_id:
        return observation
    outcome = payload.get("outcome")
    if outcome not in {"ready", "failed"}:
        return observation
    observation["outcome"] = outcome
    if outcome == "ready":
        for source, target in (
            ("observedReadyMs", "observed_ready_ms"),
            ("productionReadyMs", "production_ready_ms"),
        ):
            value = payload.get(source)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                observation[target] = value
    failure_class = payload.get("failureClass")
    if failure_class in {"timeout", "boot_id_mismatch", "unsupported_contract"}:
        observation["failure_class"] = failure_class
    return observation


@dataclass
class StartAgentServerInput:
    context: TaskProcessingContext
    sandbox_id: str
    sandbox_url: str
    sandbox_connect_token: str | None = None
    posthog_mcp_scopes: PosthogMcpScopes = "read_only"
    defer_for_clone: bool = False
    # Which boot architecture produced this run ("classic" serial launch vs "overlap"
    # launch-before-clone); labels the latency metrics so cohorts stay comparable.
    boot_path: str = "classic"
    used_snapshot: bool | None = None
    # Workflow start time (ISO 8601); when set, the activity that completes boot records
    # the wall-clock workflow-start → agent-ready total.
    workflow_start_at: str | None = None
    boot_excluded_ms: int = 0


@frozen
class CollectAgentShadowResultInput:
    sandbox_id: str
    run_id: str


@dataclass
class MarkRepoReadyInput:
    sandbox_id: str
    run_id: str
    # Clone failures are non-fatal. Materialize their expected working directories before
    # releasing the server so it can still open a session and let the agent retry the clone.
    failed_repositories: list[str] | None = None
    release_barrier: bool = True


@frozen
class StartAgentServerOutput:
    sandbox_url: str
    connect_token: str | None = None
    launch_ms: int | None = None
    prepare_ms: int | None = None
    invoke_ms: int | None = None
    health_poll_ms: int | None = None
    ready_wait_ms: int | None = None
    session_init_ms: int | None = None
    boot_phases_ms: dict[str, int] = field(default_factory=dict)
    boot_total_ms: int | None = None
    shadow_observation: dict[str, str | bool | int] = field(default_factory=dict)
    shadow_launched: bool = False


@frozen
class _LaunchParams:
    mcp_configs: list[McpServerConfig]
    relayed_mcp_servers: list[str]
    # The user the boot-time credentials were minted for, recorded as the
    # sandbox's initial session identity.
    actor_user_id: int | None
    agentsh_domains: list[str] | None
    protected_base_branch: str | None
    event_ingest_token: str | None = field(repr=False)
    task_run_session_token: str | None = field(repr=False)
    codex_run_token: str | None = field(repr=False)
    event_ingest_url: str | None
    run_policy: str


def _launch_run_policy(task: Task, run_id: str, run_state: dict[str, Any] | None) -> str:
    profile = task.stored_profile
    # The agent splits a Signals product by the run's stage itself, so it needs the product before that split.
    billing_product = resolve_sandbox_ai_product(
        task.origin_product,
        None,
        internal=task.internal,
        billing_product=(run_state or {}).get("billing_product"),
        profile_billing_product=profile.billing_product if profile else None,
    )
    policy = asdict(task_agent_run_policy(task, run_state))
    return json.dumps({**policy, "billing_product": billing_product, "run_id": run_id}, separators=(",", ":"))


def _agentsh_domains_for(ctx: TaskProcessingContext) -> list[str] | None:
    if ctx.agentsh_domain_allowlist is not None:
        return list(ctx.agentsh_domain_allowlist)
    if ctx.allowed_domains is None:
        return None
    infrastructure = enforced_egress_domains(shared_infrastructure=ctx.shared_infrastructure_egress)
    return list(dict.fromkeys([*ctx.allowed_domains, *infrastructure]))


def _network_enforcement_observation(ctx: TaskProcessingContext) -> str:
    if ctx.allowed_domains is None:
        return "unrestricted"
    if ctx.use_modal_network_allowlist:
        return "modal_requested_sandbox_created_agentsh_ready"
    return "agentsh_ready"


def _record_network_enforcement_observation(ctx: TaskProcessingContext) -> None:
    runtime = sandbox_runtime_label(ctx.use_modal_vm_sandbox)
    observation = _network_enforcement_observation(ctx)
    record_network_enforcement("startup_observed", runtime, observation, "success")


def _report_unmounted_mcp_installations(ctx: TaskProcessingContext, unmounted: Sequence[UnmountedInstallation]) -> None:
    if not unmounted:
        return
    logger.info(
        "mcp_installations_not_mounted",
        team_id=ctx.team_id,
        task_id=ctx.task_id,
        run_id=ctx.run_id,
        unmounted=unmounted_mcp_installations_log_fields(unmounted),
    )
    notice = unmounted_mcp_installations_notice(unmounted)
    if notice:
        emit_agent_log(ctx.run_id, "warn", notice)


def _start_protected_base_branch_lookup(
    ctx: TaskProcessingContext,
) -> tuple[ThreadPoolExecutor, Future[str | None]] | None:
    if not ctx.branch or not ctx.repository or not ctx.has_github_credentials:
        return None

    def _resolve() -> str | None:
        try:
            return _resolve_protected_base_branch(ctx)
        finally:
            try:
                connection.close()
            except Exception:
                pass

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"protected-base-branch-{ctx.run_id}")
    return executor, executor.submit(_resolve)


def _join_protected_base_branch_lookup(
    ctx: TaskProcessingContext, lookup: tuple[ThreadPoolExecutor, Future[str | None]] | None
) -> str | None:
    if lookup is None:
        return _resolve_protected_base_branch(ctx)

    executor, future = lookup
    try:
        return future.result(timeout=PROTECTED_BASE_BRANCH_JOIN_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning("resolve_protected_base_branch_timed_out", task_id=ctx.task_id, run_id=ctx.run_id)
        return ctx.branch
    except Exception:
        logger.warning("resolve_protected_base_branch_failed", task_id=ctx.task_id, run_id=ctx.run_id, exc_info=True)
        return ctx.branch
    finally:
        executor.shutdown(wait=False)


def _prepare_launch(ctx: TaskProcessingContext, scopes: PosthogMcpScopes, sandbox_id: str) -> _LaunchParams:
    protected_base_branch_lookup = _start_protected_base_branch_lookup(ctx)
    task = retry_on_db_connection_drop(lambda: Task.objects.select_related("created_by", "team").get(id=ctx.task_id))
    try:
        actor_user = get_task_run_credential_user(task, ctx.state)
        access_token = create_oauth_access_token_for_run(task, ctx.state, scopes=scopes, run_id=ctx.run_id)
    except OAuthTokenError:
        raise
    except Exception as e:
        if is_transient_db_error(e):
            raise
        raise OAuthTokenError(
            f"Failed to create OAuth access token for MCP auth in task {ctx.task_id}",
            {"task_id": ctx.task_id, "error": str(e)},
            cause=e,
        )

    event_stream_ingest_enabled = ctx.sandbox_event_ingest_enabled
    event_ingest_token: str | None = None
    # When the agent-proxy is configured, route the sandbox ingest POST to it instead of the
    # Django ASGI short-circuit. Only meaningful once sequenced ingest is enabled. Unset means
    # the agent falls back to POSTHOG_API_URL (Django).
    event_ingest_url: str | None = settings.TASKS_AGENT_PROXY_INGEST_URL if event_stream_ingest_enabled else None
    # Fetched once; serves both the ingest token and the imported MCP servers below.
    task_run = TaskRun.objects.filter(id=ctx.run_id, task_id=ctx.task_id, team_id=ctx.team_id).first()
    if task_run is None:
        raise SandboxExecutionError(
            "Task run not found for agent server launch",
            {"task_id": ctx.task_id, "run_id": ctx.run_id},
            cause=TaskRun.DoesNotExist(f"TaskRun {ctx.run_id} not found"),
        )
    release_task_run_milestone_claims(ctx.run_id, run_uses_dedicated_stream(task_run.state))
    task_run_session_token: str | None = None
    if event_stream_ingest_enabled or task.runtime == Task.Runtime.PI:
        try:
            run_token = create_sandbox_event_ingest_token(
                task_run, sandbox_id=sandbox_id, stream_generation=ctx.stream_generation
            )
        except Exception as e:
            raise SandboxExecutionError(
                "Failed to create sandbox task run token",
                {"task_id": ctx.task_id, "run_id": ctx.run_id, "error": str(e)},
                cause=e,
            )
        if event_stream_ingest_enabled:
            event_ingest_token = run_token
        if task.runtime == Task.Runtime.PI:
            task_run_session_token = run_token
    codex_run_token: str | None = None
    if ctx.model_access.adapter == "codex":
        codex_run_token = create_codex_subscription_run_token(task_run, sandbox_id=sandbox_id)

    mcp_configs = get_sandbox_ph_mcp_configs(
        token=access_token,
        project_id=ctx.team_id,
        scopes=scopes,
        interaction_origin=ctx.interaction_origin,
        slack_reply_context=ctx.slack_reply_context,
        task_id=str(ctx.task_id),
        origin_product=task.origin_product,
        exclude_tools=mcp_exclude_tools_for_task(task, ctx.state),
        bundled_skills=posthog_code_keeps_bundled_skills(task_run),
    )
    include_personal = include_personal_mcp_for_task(task, ctx.state)
    user_mcp = get_user_mcp_server_configs(
        token=access_token,
        team_id=ctx.team_id,
        user_id=actor_user.id if actor_user else None,
        include_personal=include_personal,
        interaction_origin=ctx.interaction_origin,
        slack_reply_context=ctx.slack_reply_context,
        allowed_installation_ids=loop_mcp_installation_allowlist(ctx.state),
        origin_product=task.origin_product,
        task_agent_key=task.mcp_builtin_agent_key,
        credential_owner_id=task.mcp_credential_owner_id,
        allowed_gateway_server_ids=task.mcp_gateway_server_allowlist,
        profile=task.stored_profile,
    )
    if user_mcp.configs:
        mcp_configs = mcp_configs + user_mcp.configs
    _report_unmounted_mcp_installations(ctx, user_mcp.unmounted)

    imported_mcp_configs = get_imported_mcp_server_configs(task_run, {config.name for config in mcp_configs})
    if imported_mcp_configs:
        mcp_configs = mcp_configs + imported_mcp_configs

    relayed_names = get_relayed_mcp_server_names(task_run, {config.name for config in mcp_configs})
    if relayed_names:
        log_with_activity_context(
            f"Resolved {len(relayed_names)} relayed MCP server name(s) for agent server: {', '.join(relayed_names)}",
            run_id=ctx.run_id,
        )

    if mcp_configs:
        log_with_activity_context(
            f"Resolved {len(mcp_configs)} MCP config(s) for agent server: {', '.join(config.name for config in mcp_configs)}",
            run_id=ctx.run_id,
        )
    else:
        emit_agent_log(
            ctx.run_id,
            "warn",
            "No MCP configs were resolved for this run. PostHog MCP tools will be unavailable in the agent session.",
        )

    agentsh_domains = _agentsh_domains_for(ctx)
    if ctx.use_modal_network_allowlist and ctx.allowed_domains is not None:
        environment_name = ctx.sandbox_environment_name or ctx.sandbox_environment_id or "selected environment"
        log_with_activity_context(
            f"Enforcing network allowlist for '{environment_name}' via Modal and agentsh", run_id=ctx.run_id
        )
    elif agentsh_domains is not None:
        environment_name = ctx.sandbox_environment_name or ctx.sandbox_environment_id or "selected environment"
        log_with_activity_context(
            f"Applying agentsh network policy for '{environment_name}' with allowlist: {format_allowed_domains_for_log(agentsh_domains)}",
            run_id=ctx.run_id,
        )
    elif ctx.sandbox_environment_id:
        environment_name = ctx.sandbox_environment_name or ctx.sandbox_environment_id
        log_with_activity_context(
            f"Sandbox environment '{environment_name}' grants full network access; starting without agentsh restrictions",
            run_id=ctx.run_id,
        )

    protected_base_branch = _join_protected_base_branch_lookup(ctx, protected_base_branch_lookup)

    return _LaunchParams(
        mcp_configs=mcp_configs,
        relayed_mcp_servers=relayed_names,
        actor_user_id=actor_user.id if actor_user else None,
        agentsh_domains=agentsh_domains,
        protected_base_branch=protected_base_branch,
        event_ingest_token=event_ingest_token,
        task_run_session_token=task_run_session_token,
        codex_run_token=codex_run_token,
        event_ingest_url=event_ingest_url,
        run_policy=_launch_run_policy(task, str(ctx.run_id), task_run.state),
    )


def _record_agent_startup_attempt(ctx: TaskProcessingContext, runtime: str) -> None:
    TaskRun.update_state_atomic(
        ctx.run_id,
        updates={
            "agent_startup_attempt": {
                "started_at": datetime.now(UTC).isoformat(),
                "repository": (ctx.repository or "").lower(),
                "provider": "pi" if ctx.task_runtime == "pi" else ctx.runtime_adapter or "claude",
                "runtime": runtime,
            },
        },
        remove_keys=["startup_failure", "startup_completed_at", "startup_provider"],
    )
    TaskRun.objects.filter(id=ctx.run_id, team_id=ctx.team_id).update(agent_status=TaskRun.AgentStatus.STARTING)


def _record_agent_startup_success(ctx: TaskProcessingContext) -> None:
    with transaction.atomic():
        run = TaskRun.objects.select_for_update().only("id", "state", "status").get(id=ctx.run_id, team_id=ctx.team_id)
        state = dict(run.state or {})
        attempt = state.get("agent_startup_attempt")
        state.pop("startup_failure", None)
        if isinstance(attempt, dict):
            state["agent_startup_success"] = {**attempt, "completed_at": datetime.now(UTC).isoformat()}
        run.state = state
        update_fields = ["state", "updated_at"]
        if not run.is_terminal:
            run.error_message = None
            update_fields.append("error_message")
        run.save(update_fields=update_fields)
        TaskRun.objects.filter(id=ctx.run_id, team_id=ctx.team_id, agent_status=TaskRun.AgentStatus.STARTING).update(
            agent_status=TaskRun.AgentStatus.READY
        )


def _invoke_start_agent_server(
    sandbox: SandboxBase,
    ctx: TaskProcessingContext,
    params: _LaunchParams,
    *,
    repo_ready_file: str | None,
    wait_for_health: bool = False,
) -> int | None:
    try:
        _enforce_subscription_support(sandbox, ctx)
        health_duration_ms = sandbox.start_agent_server(
            before_launch=lambda: _record_agent_startup_attempt(
                ctx, sandbox_runtime_label(ctx.use_modal_vm_sandbox) if isinstance(sandbox, ModalSandbox) else "unknown"
            ),
            repository=ctx.repository if len(ctx.repositories) <= 1 else None,
            task_id=ctx.task_id,
            run_id=ctx.run_id,
            mode=ctx.mode,
            create_pr=ctx.create_pr,
            auto_publish=ctx.auto_publish,
            interaction_origin=ctx.interaction_origin,
            branch=params.protected_base_branch,
            agent_runtime=ctx.task_runtime,
            runtime_adapter=ctx.runtime_adapter,
            provider=ctx.provider,
            model=ctx.model,
            reasoning_effort=ctx.reasoning_effort,
            service_tier=ctx.service_tier,
            context_window=ctx.context_window,
            fast_mode=ctx.fast_mode,
            initial_permission_mode=ctx.initial_permission_mode,
            mcp_configs=params.mcp_configs or None,
            relayed_mcp_servers=params.relayed_mcp_servers or None,
            allowed_domains=params.agentsh_domains,
            event_ingest_token=params.event_ingest_token,
            task_run_session_token=params.task_run_session_token,
            event_ingest_url=params.event_ingest_url,
            repo_ready_file=repo_ready_file,
            wait_for_health=wait_for_health,
            rtk_enabled=ctx.rtk_enabled,
            benjamin_enabled=ctx.benjamin_enabled,
            pi_acp_conversation=ctx.pi_acp_conversation_enabled,
            claude_model_access=ctx.model_access.access_for("claude"),
            codex_model_access=ctx.model_access.access_for("codex"),
            codex_run_token=params.codex_run_token,
            sandbox_runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox)
            if isinstance(sandbox, ModalSandbox)
            else None,
            run_policy=params.run_policy,
        )
        return health_duration_ms if isinstance(health_duration_ms, int) else None

    except SandboxControlPlaneError:
        raise
    except ProcessTaskError:
        if params.agentsh_domains is not None:
            _emit_agentsh_log_tail(ctx, sandbox)
        _emit_agent_server_log_tail(ctx, sandbox)
        raise
    except Exception as e:
        if params.agentsh_domains is not None:
            _emit_agentsh_log_tail(ctx, sandbox)
        _emit_agent_server_log_tail(ctx, sandbox)
        raise SandboxExecutionError(
            "Failed to start agent server in sandbox",
            {
                "task_id": ctx.task_id,
                "sandbox_id": sandbox.id,
                "repository": ctx.repository,
                "error": str(e),
            },
            cause=e,
        )


def _enforce_subscription_support(sandbox: SandboxBase, ctx: TaskProcessingContext) -> None:
    adapter = ctx.model_access.adapter
    if adapter is None:
        return
    plan_name = SUBSCRIPTION_PLAN_NAMES[adapter]
    flag = SUBSCRIPTION_CLI_FLAGS[adapter]
    result = sandbox.execute(f"grep -q -- {flag} /scripts/node_modules/.bin/agent-server", timeout_seconds=10)
    if result.exit_code != 0:
        raise ProcessTaskFatalError(
            f"This sandbox build cannot use your {plan_name} yet. Start a new task. "
            f'To use PostHog credits instead, turn off "Use your {plan_name} for cloud tasks".',
            {"task_id": ctx.task_id, "run_id": ctx.run_id},
            cause=RuntimeError(f"agent-server lacks {flag}"),
            capture=False,
        )


def _record_agent_server_launch(sandbox: SandboxBase, ctx: TaskProcessingContext, params: _LaunchParams) -> None:
    if params.mcp_configs and params.actor_user_id is not None:
        mark_sandbox_mcp_session(sandbox.id, params.actor_user_id)
    try:
        TaskRun.update_state_atomic(
            ctx.run_id,
            updates={"rtk_effective": ctx.rtk_enabled, "benjamin_effective": ctx.benjamin_enabled},
        )
    except Exception:
        logger.warning("persist_effective_toggles_failed", run_id=ctx.run_id, exc_info=True)


def _spawn_post_ready_diagnostics(
    ctx: TaskProcessingContext, sandbox: SandboxBase, agentsh_domains: list[str] | None
) -> None:
    def _run() -> None:
        try:
            _restore_native_git_stat_checks(ctx, sandbox)
        except Exception:
            logger.warning("restore_native_git_stat_checks_failed", run_id=ctx.run_id, exc_info=True)
        try:
            if agentsh_domains is not None:
                emit_agent_log(ctx.run_id, "debug", "agentsh policy initialized successfully")
                _emit_agentsh_log_tail(ctx, sandbox)
            _emit_agent_server_log_tail(ctx, sandbox)
        except Exception:
            logger.warning("post_ready_diagnostics_failed", run_id=ctx.run_id, exc_info=True)
        finally:
            try:
                connection.close()
            except Exception:
                pass

    threading.Thread(target=_run, name=f"post-ready-diag-{ctx.run_id}", daemon=True).start()


def _restore_native_git_stat_checks(ctx: TaskProcessingContext, sandbox: SandboxBase) -> None:
    if not ctx.baked_repo_clone_enabled or ctx.custom_image_name != DEV_STACK_IMAGE_NAME or not ctx.repositories:
        return
    unset_commands = [
        f"git -C {shlex.quote(sandbox_repo_path(repository))} config --unset {setting}"
        for repository in ctx.repositories
        for setting in ("core.checkStat", "core.trustctime")
    ]
    sandbox.execute("; ".join([*unset_commands, "true"]), timeout_seconds=30)


def _record_boot_total(input: StartAgentServerInput) -> int | None:
    """Record workflow-start → agent-ready wall-clock; returns the total for the activity output."""
    if not input.workflow_start_at:
        return None
    try:
        started_at = datetime.fromisoformat(input.workflow_start_at)
        # Temporal start_time is tz-aware UTC; treat a naive value as UTC rather than
        # letting the aware-naive subtraction raise. Metrics must never fail the boot.
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        boot_total_ms = max(0, int((datetime.now(UTC) - started_at).total_seconds() * 1000) - input.boot_excluded_ms)
    except (TypeError, ValueError):
        logger.warning("boot_total_unparseable_start_time", workflow_start_at=input.workflow_start_at)
        return None
    record_boot_total_ms(
        boot_total_ms,
        boot_path=input.boot_path,
        used_snapshot=input.used_snapshot,
        has_repo=input.context.repository is not None,
        origin_product=input.context.origin_product,
        runtime=sandbox_runtime_label(input.context.use_modal_vm_sandbox),
    )
    return boot_total_ms


def _read_agent_boot_metrics(sandbox: SandboxBase, input: StartAgentServerInput) -> tuple[int | None, dict[str, int]]:
    ctx = input.context
    runtime = sandbox_runtime_label(ctx.use_modal_vm_sandbox)
    with StepTimer(
        "read_agent_boot_metrics",
        origin_product=ctx.origin_product,
        runtime=runtime,
        boot_path=input.boot_path,
        used_snapshot=input.used_snapshot,
    ):
        session_init_ms, boot_phases_ms = sandbox.read_agent_server_boot_metrics()
    if session_init_ms is not None:
        record_agent_server_session_init_ms(
            session_init_ms, boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
        )
    record_agent_server_boot_phases_ms(
        boot_phases_ms,
        input.boot_path,
        used_snapshot=input.used_snapshot,
        origin_product=ctx.origin_product,
        runtime=runtime,
    )
    return session_init_ms, boot_phases_ms


SANDBOX_IMAGE_STARTUP_FAILURE_REASONS = frozenset(
    {"proxy_invalid", "shell_tool_missing", "cli_version_too_old", "bypass_root"}
)


def _startup_failure_needs_user_action(ctx: TaskProcessingContext, failure: AgentStartupFailure) -> bool:
    if failure.reason in SANDBOX_IMAGE_STARTUP_FAILURE_REASONS:
        return False
    if failure.reason != "credential_unavailable":
        return True
    model_access = ctx.codex_model_access if failure.provider == "codex" else ctx.claude_model_access
    return model_access == "own-subscription"


def _record_agent_startup_failure(ctx: TaskProcessingContext, sandbox_id: str, error: Exception) -> None:
    if not isinstance(error, AgentServerStartupError) or error.run_id != ctx.run_id:
        return
    TaskRun.update_state_atomic(ctx.run_id, updates={"startup_failure": asdict(error.startup_failure)})
    if error.startup_failure.retryability == "requires_action":
        message = error.message
        if error.startup_failure.reason == "credential_unavailable":
            message = (
                CODEX_CREDENTIAL_UNAVAILABLE_MESSAGE
                if error.startup_failure.provider == "codex"
                else CLAUDE_CREDENTIAL_UNAVAILABLE_MESSAGE
            )
        context = {"run_id": ctx.run_id, "sandbox_id": sandbox_id}
        if _startup_failure_needs_user_action(ctx, error.startup_failure):
            raise AgentStartupActionRequiredError(message, context, error) from error
        raise ProcessTaskFatalError(message, context, error, capture=False) from error


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def start_agent_server(input: StartAgentServerInput) -> StartAgentServerOutput:
    """Start the agent-server HTTP server in the sandbox.

    Sandbox credentials (sandbox_url, connect_token) are passed directly via input
    from the sandbox provisioning output.
    """
    ctx = input.context

    with (
        log_activity_execution(
            "start_agent_server",
            sandbox_id=input.sandbox_id,
            boot_path=input.boot_path,
            used_snapshot=input.used_snapshot,
            **ctx.to_log_context(),
        ),
        launch_preparation_metric_context(
            boot_path=input.boot_path,
            runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
            origin_product=ctx.origin_product,
            used_snapshot=input.used_snapshot,
        ),
        guard_organization_execution(ctx.team_id),
    ):
        log_with_activity_context("Starting agent server", run_id=ctx.run_id)

        with StepTimer("sandbox_lookup"):
            sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
        # Classic (non-deferred) path only: any clone has already happened by now, so a missing
        # repo directory can never appear later. The deferred/overlap path clones in parallel
        # and gates the session on the repo-ready barrier instead.
        _ensure_repository_on_disk(ctx, sandbox)
        runtime = sandbox_runtime_label(ctx.use_modal_vm_sandbox)
        with StepTimer(
            "agent_server_prepare", boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
        ) as prepare_timer:
            params = _prepare_launch(ctx, input.posthog_mcp_scopes, input.sandbox_id)

        with StepTimer(
            "agent_server_ready", boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
        ) as ready_timer:
            shadow_launched = _launch_agent_shadow(ctx, sandbox)
            invoke_ms: int | None
            health_poll_ms: int | None
            if sandbox.supports_combined_agent_server_start_and_health():
                start_time = time.perf_counter()
                health_poll_ms = None
                invoke_status = "COMPLETED"
                health_status = "COMPLETED"
                start_and_health_ms = None
                try:
                    health_poll_ms = _invoke_start_agent_server(
                        sandbox, ctx, params, repo_ready_file=None, wait_for_health=True
                    )
                except ProcessTaskError as error:
                    failed_health_ms = error.context.get("health_poll_ms")
                    health_poll_ms = failed_health_ms if isinstance(failed_health_ms, int) else None
                    failed_start_and_health_ms = error.context.get("start_and_health_ms")
                    start_and_health_ms = (
                        failed_start_and_health_ms if isinstance(failed_start_and_health_ms, int) else None
                    )
                    invoke_status = "COMPLETED" if health_poll_ms is not None else "FAILED"
                    health_status = "FAILED"
                    _record_agent_startup_failure(ctx, input.sandbox_id, error)
                    raise
                finally:
                    if start_and_health_ms is None:
                        start_and_health_ms = int((time.perf_counter() - start_time) * 1000)
                    invoke_ms = (
                        max(0, start_and_health_ms - health_poll_ms)
                        if health_poll_ms is not None
                        else start_and_health_ms
                    )
                    record_agent_server_step_ms(
                        "agent_server_invoke",
                        invoke_ms,
                        input.boot_path,
                        status=invoke_status,
                        used_snapshot=input.used_snapshot,
                        origin_product=ctx.origin_product,
                        runtime=runtime,
                    )
                    if health_poll_ms is not None:
                        record_agent_server_step_ms(
                            "agent_server_health",
                            health_poll_ms,
                            input.boot_path,
                            status=health_status,
                            used_snapshot=input.used_snapshot,
                            origin_product=ctx.origin_product,
                            runtime=runtime,
                        )
            else:
                with StepTimer(
                    "agent_server_invoke",
                    used_snapshot=input.used_snapshot,
                    boot_path=input.boot_path,
                    origin_product=ctx.origin_product,
                    runtime=runtime,
                ) as invoke_timer:
                    _invoke_start_agent_server(sandbox, ctx, params, repo_ready_file=None)
                with StepTimer(
                    "agent_server_health",
                    used_snapshot=input.used_snapshot,
                    boot_path=input.boot_path,
                    origin_product=ctx.origin_product,
                    runtime=runtime,
                ) as health_timer:
                    try:
                        sandbox.wait_for_agent_server_ready(
                            params.agentsh_domains,
                            claude_model_access=ctx.model_access.access_for("claude"),
                        )
                    except Exception as error:
                        _record_agent_startup_failure(ctx, input.sandbox_id, error)
                        raise
                invoke_ms = invoke_timer.elapsed_ms
                health_poll_ms = health_timer.elapsed_ms
            _record_agent_server_launch(sandbox, ctx, params)

        _record_agent_startup_success(ctx)
        _record_network_enforcement_observation(ctx)

        log_with_activity_context(f"Agent server started at {input.sandbox_url}", run_id=ctx.run_id)
        activity.logger.info(f"Agent server started at {input.sandbox_url} for task {ctx.task_id}")

        session_init_ms, boot_phases_ms = _read_agent_boot_metrics(sandbox, input)
        boot_total_ms = _record_boot_total(input)

        _spawn_post_ready_diagnostics(ctx, sandbox, params.agentsh_domains)

        return StartAgentServerOutput(
            sandbox_url=input.sandbox_url,
            connect_token=input.sandbox_connect_token,
            prepare_ms=prepare_timer.elapsed_ms,
            invoke_ms=invoke_ms,
            health_poll_ms=health_poll_ms,
            ready_wait_ms=ready_timer.elapsed_ms,
            session_init_ms=session_init_ms,
            boot_phases_ms=boot_phases_ms,
            boot_total_ms=boot_total_ms,
            shadow_launched=shadow_launched,
        )


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def launch_agent_server(input: StartAgentServerInput) -> StartAgentServerOutput:
    ctx = input.context

    with (
        log_activity_execution(
            "launch_agent_server",
            sandbox_id=input.sandbox_id,
            boot_path=input.boot_path,
            used_snapshot=input.used_snapshot,
            **ctx.to_log_context(),
        ),
        launch_preparation_metric_context(
            boot_path=input.boot_path,
            runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
            origin_product=ctx.origin_product,
            used_snapshot=input.used_snapshot,
        ),
        guard_organization_execution(ctx.team_id),
    ):
        log_with_activity_context("Launching agent server (deferred readiness)", run_id=ctx.run_id)

        with StepTimer("sandbox_lookup"):
            sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
        repo_ready_file = REPO_READY_FILE if input.defer_for_clone else None
        runtime = sandbox_runtime_label(ctx.use_modal_vm_sandbox)
        with StepTimer(
            "agent_server_prepare", boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
        ) as prepare_timer:
            params = _prepare_launch(ctx, input.posthog_mcp_scopes, input.sandbox_id)

        with StepTimer(
            "agent_server_launch", boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
        ) as launch_timer:
            shadow_launched = _launch_agent_shadow(ctx, sandbox)
            with StepTimer(
                "agent_server_invoke", boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
            ) as invoke_timer:
                _invoke_start_agent_server(sandbox, ctx, params, repo_ready_file=repo_ready_file)
            _record_agent_server_launch(sandbox, ctx, params)

        activity.logger.info(f"Agent server process launched for task {ctx.task_id}")
        return StartAgentServerOutput(
            sandbox_url=input.sandbox_url,
            connect_token=input.sandbox_connect_token,
            launch_ms=launch_timer.elapsed_ms,
            prepare_ms=prepare_timer.elapsed_ms,
            invoke_ms=invoke_timer.elapsed_ms,
            shadow_launched=shadow_launched,
        )


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def mark_repo_ready(input: MarkRepoReadyInput) -> None:
    posthoganalytics.tag("run_id", input.run_id)
    with StepTimer("sandbox_lookup"):
        sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
    for repository in input.failed_repositories or []:
        repo_path = sandbox_repo_path(repository)
        result = sandbox.execute(f"mkdir -p {shlex.quote(repo_path)}", timeout_seconds=10)
        if result.exit_code != 0:
            raise RuntimeError(f"Failed to create fallback workspace for {repository}: {result.stderr}")
    if input.release_barrier:
        with StepTimer("release_repository_gate"):
            sandbox.mark_repo_ready(REPO_READY_FILE)
    if input.failed_repositories:
        action = "released agent with" if input.release_barrier else "created"
        emit_agent_log(
            input.run_id,
            "warn",
            f"Repository clone failed; {action} empty workspace for: {', '.join(input.failed_repositories)}",
        )
    elif input.release_barrier:
        log_with_activity_context("Repo ready; released agent-server session barrier", run_id=input.run_id)


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def await_agent_server_ready(input: StartAgentServerInput) -> StartAgentServerOutput:
    ctx = input.context

    with (
        log_activity_execution(
            "await_agent_server_ready",
            sandbox_id=input.sandbox_id,
            boot_path=input.boot_path,
            used_snapshot=input.used_snapshot,
            **ctx.to_log_context(),
        ),
        launch_preparation_metric_context(
            boot_path=input.boot_path,
            runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
            origin_product=ctx.origin_product,
            used_snapshot=input.used_snapshot,
        ),
        guard_organization_execution(ctx.team_id),
    ):
        with StepTimer("sandbox_lookup"):
            sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
        agentsh_domains = _agentsh_domains_for(ctx)
        attempt = current_activity_attempt()
        runtime = sandbox_runtime_label(ctx.use_modal_vm_sandbox)
        prepare_ms: int | None = None
        invoke_ms: int | None = None

        try:
            with StepTimer(
                "agent_server_ready", boot_path=input.boot_path, origin_product=ctx.origin_product, runtime=runtime
            ) as ready_timer:
                if attempt == 1:
                    with StepTimer(
                        "agent_server_health",
                        boot_path=input.boot_path,
                        origin_product=ctx.origin_product,
                        runtime=runtime,
                    ) as health_timer:
                        sandbox.wait_for_agent_server_ready(
                            agentsh_domains,
                            claude_model_access=ctx.model_access.access_for("claude"),
                        )
                else:
                    logger.warning(
                        "agent_server_readiness_retry_recovery",
                        task_id=ctx.task_id,
                        run_id=ctx.run_id,
                        sandbox_id=input.sandbox_id,
                        attempt=attempt,
                    )
                    _ensure_repository_on_disk(ctx, sandbox)
                    with StepTimer(
                        "agent_server_prepare",
                        boot_path=input.boot_path,
                        origin_product=ctx.origin_product,
                        runtime=runtime,
                    ) as prepare_timer:
                        params = _prepare_launch(ctx, input.posthog_mcp_scopes, input.sandbox_id)
                    prepare_ms = prepare_timer.elapsed_ms
                    with StepTimer(
                        "agent_server_invoke",
                        boot_path=input.boot_path,
                        origin_product=ctx.origin_product,
                        runtime=runtime,
                    ) as invoke_timer:
                        _invoke_start_agent_server(sandbox, ctx, params, repo_ready_file=None)
                    invoke_ms = invoke_timer.elapsed_ms
                    with StepTimer(
                        "agent_server_health",
                        boot_path=input.boot_path,
                        origin_product=ctx.origin_product,
                        runtime=runtime,
                    ) as health_timer:
                        sandbox.wait_for_agent_server_ready(
                            agentsh_domains,
                            claude_model_access=ctx.model_access.access_for("claude"),
                        )
                    _record_agent_server_launch(sandbox, ctx, params)
        except Exception as error:
            if attempt > 1:
                increment_agent_server_readiness_retry(
                    attempt,
                    "failed",
                    boot_path=input.boot_path,
                    origin_product=ctx.origin_product,
                    runtime=runtime,
                )
            if not isinstance(error, SandboxControlPlaneError):
                if agentsh_domains is not None:
                    _emit_agentsh_log_tail(ctx, sandbox)
                _emit_agent_server_log_tail(ctx, sandbox)
            _record_agent_startup_failure(ctx, input.sandbox_id, error)
            raise

        if attempt > 1:
            increment_agent_server_readiness_retry(
                attempt,
                "succeeded",
                boot_path=input.boot_path,
                origin_product=ctx.origin_product,
                runtime=runtime,
            )

        _record_network_enforcement_observation(ctx)

        _record_agent_startup_success(ctx)
        log_with_activity_context(f"Agent server ready at {input.sandbox_url}", run_id=ctx.run_id)
        activity.logger.info(f"Agent server ready at {input.sandbox_url} for task {ctx.task_id}")

        session_init_ms, boot_phases_ms = _read_agent_boot_metrics(sandbox, input)
        boot_total_ms = _record_boot_total(input)

        _spawn_post_ready_diagnostics(ctx, sandbox, agentsh_domains)

        return StartAgentServerOutput(
            sandbox_url=input.sandbox_url,
            connect_token=input.sandbox_connect_token,
            prepare_ms=prepare_ms,
            invoke_ms=invoke_ms,
            health_poll_ms=health_timer.elapsed_ms,
            ready_wait_ms=ready_timer.elapsed_ms,
            session_init_ms=session_init_ms,
            boot_phases_ms=boot_phases_ms,
            boot_total_ms=boot_total_ms,
        )


@activity.defn
@asyncify
def collect_agent_shadow_result(input: CollectAgentShadowResultInput) -> dict[str, str | bool | int]:
    sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
    return _read_agent_shadow_result(sandbox, input.run_id)
