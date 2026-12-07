import re
import shlex
import asyncio
import logging
import functools
import threading
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from django.conf import settings
from django.utils import timezone

import requests
import posthoganalytics
from temporalio import activity

from posthog.dataclasses import frozen
from posthog.egress.github.transport import GitHubEgressBudgetExhausted, GitHubRateLimitError
from posthog.integrations import IntegrationManager, IntegrationNotFound
from posthog.models.github_integration_base import GitHubIntegrationError
from posthog.models.integration import GitHubIntegration, GitLabIntegration, GitLabIntegrationError
from posthog.models.user_integration import ReauthorizationRequired
from posthog.temporal.common.activity_context import current_activity_attempt
from posthog.temporal.common.utils import asyncify

from products.context_layer.backend.facade import api as context_layer_facade
from products.tasks.backend.constants import DEV_STACK_IMAGE_NAME, filter_user_sandbox_env_vars
from products.tasks.backend.exceptions import (
    ComputeBillingLimitError,
    CredentialUnavailableError,
    GitHubAuthenticationError,
    GitHubRateLimitedError,
    GitHubTokenRetryError,
    OAuthTokenError,
    ProcessTaskError,
    ProcessTaskTransientError,
    RepositoryAccessError,
    RepositoryCloneError,
    ResumeSnapshotCredentialScrubError,
    SandboxCreationAttemptTimedOutError,
    SandboxNetworkPolicyError,
    TaskInvalidStateError,
    TaskNotFoundError,
)
from products.tasks.backend.logic.services.agentsh import (
    _get_debug_only_domains,
    _get_debug_only_ports,
    enforced_egress_domains,
)
from products.tasks.backend.logic.services.compute_quota import get_compute_quota_denial_reason
from products.tasks.backend.logic.services.connection_token import SANDBOX_JWT_STATE_KID_KEY, get_sandbox_jwt_public_key
from products.tasks.backend.logic.services.network_policy import (
    EffectiveNetworkPolicy,
    NetworkPolicyValidationError,
    compile_network_policy,
)
from products.tasks.backend.logic.services.sandbox import (
    MODAL_LOCAL_BUILD_PROVIDERS,
    ExecutionResult,
    SandboxBase,
    SandboxConfig,
    SandboxTemplate,
    get_sandbox_class_for_run_backend,
    get_sandbox_class_for_sandbox_id,
    needs_full_history,
    parse_clone_phases,
    parse_requested_sandbox_template,
    pinned_agent_version,
    redact_sandbox_command,
    sandbox_repo_path,
    workload_for_origin_product,
)
from products.tasks.backend.logic.services.sandbox_teardown import (
    PROVISIONING_ATTEMPT_TAG,
    finish_provisioning_attempt,
    record_provisioned_sandbox,
    start_provisioning_attempt,
    tear_down_earlier_attempts,
)
from products.tasks.backend.logic.services.sandbox_usage import close_sandbox_session, enforce_active_session_cap
from products.tasks.backend.models import SANDBOX_CONNECTION_STATE_KEYS, SandboxSession, SandboxSnapshot, Task, TaskRun
from products.tasks.backend.state_accessors import OwnershipVersion
from products.tasks.backend.temporal.metrics import (
    StepTimer,
    increment_resume_mode,
    increment_snapshot_restore,
    increment_snapshot_usage,
    modal_sandbox_backend_label,
    record_network_enforcement,
    record_repository_clone_phases_ms,
    record_sandbox_created,
    resume_mode_label,
    sandbox_runtime_label,
)
from products.tasks.backend.temporal.oauth import create_oauth_access_token_for_run, create_wizard_oauth_access_token
from products.tasks.backend.temporal.observability import (
    emit_agent_log,
    log_activity_execution,
    log_with_activity_context,
)
from products.tasks.backend.temporal.process_task.activities.get_pr_context import (
    DEFAULT_GITHUB_RATE_LIMIT_BACKOFF_SECONDS,
)
from products.tasks.backend.temporal.process_task.organization import check_organization_execution
from products.tasks.backend.temporal.process_task.sandbox_connection import (
    persist_sandbox_connection,
    prepare_sandbox_connection,
)
from products.tasks.backend.temporal.process_task.sandbox_credentials import (
    apply_github_credentials_to_sandbox,
    clear_github_env_from_gitlab_sandbox,
    replace_sandbox_credentials,
    sandbox_credential_lock,
    set_git_remote_token,
)
from products.tasks.backend.temporal.process_task.utils import (
    PrAuthorshipMode,
    forget_cached_github_tokens,
    get_git_identity_env_vars,
    get_pr_authorship_mode,
    get_readonly_github_token,
    get_sandbox_api_url,
    get_sandbox_github_token,
    get_sandbox_name_for_task,
    get_sandbox_otel_env_vars,
    get_task_run_credential_user,
    mcp_exec_skills_env_vars,
    parse_run_state,
    resolve_installation_github_integration,
    resolve_readonly_github_integration,
    run_gateway_env_vars,
)

from .cleanup_sandbox import CleanupSandboxInput, cleanup_sandbox_now
from .get_task_processing_context import CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY, TaskProcessingContext
from .persist_agent_memory import MemoryEventIdentity, restore_agent_memory_into_sandbox

logger = logging.getLogger(__name__)
SANDBOX_CREATION_CANCELLATION_WAIT_SECONDS = 10
SANDBOX_CREATION_HEARTBEAT_SECONDS = 1
REPOSITORY_CLONE_RETRY_DELAYS_SECONDS = (1, 2, 16, 32, 64)
# A 429 from the egress proxy means another transfer holds the slot, not that the clone
# is broken. Wait out the ordinary clone delays' budget instead of exhausting every
# attempt while the peer transfers are still inside their own transfer deadline.
EGRESS_CAPACITY_RETRY_DELAYS_SECONDS = (10, 30, 60, 90)
GITHUB_TOKEN_RETRY_DELAYS_SECONDS = (1, 2, 16, 32, 64)

NETWORK_RESTRICTED_AGENT_ENV = {
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
}


@dataclass
class PrepareSandboxForRepositoryInput:
    context: TaskProcessingContext


@dataclass(frozen=True)
class PrepareSandboxForRepositoryOutput:
    sandbox_name: str
    repository: str | None
    github_token: str
    branch: str | None
    environment_variables: dict[str, str]
    snapshot_id: str | None
    snapshot_external_id: str | None
    used_snapshot: bool
    should_create_snapshot: bool
    shallow_clone: bool
    image_source: str
    image_source_label: str
    snapshot_mount_path: str | None = None
    snapshot_source: str = "none"
    sandbox_creation_timeout_seconds: int = 300
    sandbox_creation_cancellable: bool = False
    gitlab_token: str = ""


@dataclass
class CreateSandboxForRepositoryInput:
    context: TaskProcessingContext
    prepared: PrepareSandboxForRepositoryOutput


@frozen
class CreateSandboxForRepositoryOutput:
    sandbox_id: str
    sandbox_url: str
    connect_token: str | None
    used_snapshot: bool | None = None
    create_ms: int | None = None
    jwt_kid: str | None = None
    ttl_expires_at: str | None = None
    dev_stack_preview_sized: bool = False
    custom_image_fallback_reason: str | None = None


@frozen
class GetSandboxForRepositoryOutput:
    sandbox_id: str
    sandbox_url: str
    connect_token: str | None
    used_snapshot: bool
    should_create_snapshot: bool
    jwt_kid: str | None = None
    agent_server_launched: bool = False
    boot_path: str = "classic"
    image_source: str | None = None
    create_ms: int | None = None
    clone_ms: int | None = None
    checkout_ms: int | None = None
    launch_ms: int | None = None
    agent_prepare_ms: int | None = None
    agent_invoke_ms: int | None = None
    dev_stack_preview_sized: bool = False
    agent_shadow_launched: bool = False
    custom_image_fallback_reason: str | None = None


@dataclass
class CloneRepositoryInSandboxOutput:
    clone_ms: int | None = None


@dataclass
class CheckoutBranchInSandboxOutput:
    checkout_ms: int | None = None


@dataclass(frozen=False)
class CloneRepositoryInSandboxInput:
    context: TaskProcessingContext
    sandbox_id: str
    repository: str
    github_token: str
    shallow_clone: bool
    gitlab_token: str = ""


@dataclass
class CheckoutBranchInSandboxInput:
    context: TaskProcessingContext
    sandbox_id: str
    repository: str
    branch: str
    github_token: str
    shallow_clone: bool
    used_snapshot: bool


# Kept in sync with products/desktop/scripts/wait-cloud-task-bootstrap.sh, which the agent
# runs to block on the build and read its result.
DESKTOP_BOOTSTRAP_STATE_DIR = "/tmp/posthog-desktop-bootstrap"
DESKTOP_BOOTSTRAP_WAIT_SCRIPT = "scripts/wait-cloud-task-bootstrap.sh"
DESKTOP_BOOTSTRAP_TIMEOUT_SECONDS = 15 * 60


def _prepare_posthog_desktop_cloud_task(ctx: TaskProcessingContext, sandbox: SandboxBase, repository: str) -> None:
    """Start building Desktop workspace exports from the task's checked-out source.

    The dev-stack image warms pnpm's content-addressed store but deliberately does
    not retain checkout-specific node_modules or dist directories. Prepare only the
    internal PostHog checkout that uses that image, after its final branch is in place.

    The build runs detached so the agent does not wait for it before its first turn.
    Most tasks never touch Desktop, and the ones that do wait on the state directory
    through `pnpm bootstrap:cloud-task:wait`. A failed launch is logged and not raised,
    because the agent can still run the bootstrap itself.
    """
    if (
        not ctx.desktop_workspace_warm_enabled
        or ctx.custom_image_name != DEV_STACK_IMAGE_NAME
        or repository.casefold() != "posthog/posthog"
        or sandbox.config.image_fallback
    ):
        return

    repo_path = f"{sandbox_repo_path(repository)}/products/desktop"
    state_dir = shlex.quote(DESKTOP_BOOTSTRAP_STATE_DIR)
    # `timeout` replaces the deadline the blocking exec used to enforce. Its exit code is
    # renamed into place so the wait script never reads a partial file.
    build = (
        f"timeout -k 30 {DESKTOP_BOOTSTRAP_TIMEOUT_SECONDS} pnpm bootstrap:cloud-task > {state_dir}/log 2>&1 & "
        f"echo $! > {state_dir}/build.pid; wait $!; "
        f"echo $? > {state_dir}/exit.tmp && mv {state_dir}/exit.tmp {state_dir}/exit"
    )
    # Exit 3 skips a branch without the wait script, because its agent cannot wait on the build.
    # A retried clone activity recloned the tree under any running build, so stop that build first.
    # `timeout` leads its own process group, hence the second kill.
    # setsid detaches the build because the sandbox runtime reaps exec children on return.
    launch = (
        f"cd {shlex.quote(repo_path)} || exit 1; "
        f"[ -f {DESKTOP_BOOTSTRAP_WAIT_SCRIPT} ] || exit 3; "
        f"if [ -f {state_dir}/launcher.pid ] && [ ! -f {state_dir}/exit ]; then "
        f'kill -TERM "$(cat {state_dir}/launcher.pid)" 2>/dev/null; '
        f'kill -TERM -- "-$(cat {state_dir}/build.pid 2>/dev/null)" 2>/dev/null; fi; '
        f"rm -rf {state_dir} && mkdir -p {state_dir} && date +%s > {state_dir}/started || exit 1; "
        f"setsid sh -c {shlex.quote(build)} > /dev/null 2>&1 < /dev/null & "
        f"echo $! > {state_dir}/launcher.pid"
    )
    try:
        with StepTimer("desktop_workspace_launch"):
            result = sandbox.execute(launch, timeout_seconds=30)
    except Exception as e:
        logger.warning("desktop_bootstrap_launch_failed", extra={"run_id": ctx.run_id, "error": str(e)})
        return
    if result.exit_code == 3:
        log_with_activity_context("Skipped Desktop workspace preparation: branch has no wait script", run_id=ctx.run_id)
        return
    if result.exit_code != 0:
        logger.warning(
            "desktop_bootstrap_launch_failed",
            extra={"run_id": ctx.run_id, "exit_code": result.exit_code, "stderr": result.stderr[-500:]},
        )
        return
    log_with_activity_context("Started Desktop workspace preparation in the background", run_id=ctx.run_id)


@dataclass
class InjectFreshTokensOnResumeInput:
    context: TaskProcessingContext
    sandbox_id: str
    repository: str | None


@frozen
class RestoreSandboxConnectionStateInput:
    run_id: str
    sandbox_id: str
    sandbox_url: str
    connect_token: str | None
    jwt_kid: str | None = None


@dataclass
class InvalidateResumeSnapshotInput:
    run_id: str
    snapshot_external_id: str | None = None


def _compile_sandbox_network_policy(
    allowed_domains: list[str], *, shared_infrastructure: bool = True
) -> EffectiveNetworkPolicy:
    return compile_network_policy(
        allowed_domains,
        infrastructure_domains=enforced_egress_domains(shared_infrastructure=shared_infrastructure),
        debug_domains=_get_debug_only_domains() if settings.DEBUG else [],
        debug_ports=_get_debug_only_ports() if settings.DEBUG else [],
    )


def _to_modal_domain_allowlist(allowed_domains: list[str]) -> list[str]:
    return list(_compile_sandbox_network_policy(allowed_domains).modal_domains)


def _apply_modal_network_policy(
    config: SandboxConfig,
    ctx: TaskProcessingContext,
    *,
    use_vm_sandbox: bool,
) -> None:
    if ctx.allowed_domains is None:
        return
    if use_vm_sandbox and not ctx.use_modal_network_allowlist:
        record_network_enforcement("configuration_validation", "vm", "modal", "failure")
        raise SandboxNetworkPolicyError(
            "A restricted sandbox cannot start on the VM runtime without Modal network enforcement.",
            {"run_id": ctx.run_id, "network_policy_fingerprint": ctx.network_policy_fingerprint},
            cause=RuntimeError("restricted VM network interlock failed"),
        )
    if not ctx.use_modal_network_allowlist:
        return
    if ctx.modal_domain_allowlist is None or ctx.network_policy_fingerprint is None:
        try:
            policy = _compile_sandbox_network_policy(
                ctx.allowed_domains, shared_infrastructure=ctx.shared_infrastructure_egress
            )
        except NetworkPolicyValidationError as error:
            record_network_enforcement(
                "configuration_validation", sandbox_runtime_label(use_vm_sandbox), "modal", "failure"
            )
            raise SandboxNetworkPolicyError(
                "This sandbox environment has no valid Modal network policy. Update its network settings and run the task again.",
                {"run_id": ctx.run_id, "sandbox_environment_id": ctx.sandbox_environment_id},
                cause=error,
            ) from error
        config.outbound_domain_allowlist = list(policy.modal_domains)
        config.network_policy_fingerprint = policy.fingerprint
        return
    config.outbound_domain_allowlist = list(ctx.modal_domain_allowlist)
    config.network_policy_fingerprint = ctx.network_policy_fingerprint


def _prewarmed_resume_needs_fresh_agent(
    ctx: TaskProcessingContext,
    prepared: PrepareSandboxForRepositoryOutput,
    sandbox: SandboxBase,
    *,
    used_snapshot: bool,
) -> bool:
    """Whether a restored full snapshot bundled an agent that cannot idle before the resumed prompt.

    A repository snapshot (``snapshot_id``) restores a full filesystem, so it supplies the
    snapshot's own agent binary too and needs the same probe. A directory resume keeps the
    vetted image's agent.
    """
    # `prewarmedResumeMessageDriven` is an ACP capability, advertised and consumed only by the
    # ACP agent server. The Pi server dispatches no startup turn and downloads its session
    # history from the API instead of the snapshot, so probing a Pi bundle for the string
    # rejects a healthy snapshot and re-clones the repository for no behavior change.
    if ctx.task_runtime == Task.Runtime.PI:
        return False
    if (
        not used_snapshot
        or prepared.snapshot_external_id is not None
        or not (ctx.state or {}).get("prewarmed")
        or not (ctx.state or {}).get("resume_from_run_id")
    ):
        return False
    try:
        return not sandbox.agent_server_supports_prewarmed_resume_message_driven()
    except Exception:
        logger.warning("prewarmed_resume_agent_capability_probe_failed", extra={"run_id": ctx.run_id})
        return True


def _repository_snapshot_integration_id(ctx: TaskProcessingContext, *, has_repo: bool) -> int | None:
    """The integration to look up a repository-setup snapshot under, or None to clone instead.

    A read-only run never restores one. Those snapshots carry the token their creator cloned with in every
    `.git/config`, which is the write-capable installation token for a task sandbox, and nothing
    rewrites a restored remote before the agent starts unless a branch is checked out. They are
    also arbitrarily old, and a run without a branch never fetches, so a scout would read a tree
    from whenever the snapshot was taken. A fresh clone with the read-only mint is the only tree
    that holds both guarantees.
    """
    if (
        not has_repo
        or ctx.custom_image_name
        or ctx.github_read_access
        or ctx.github_token_scope is not None
        or ctx.github_api_read_access_requested
    ):
        return None
    return ctx.github_integration_id


def _retry_delay(delays: tuple[int, ...], attempt: int) -> timedelta | None:
    if attempt <= len(delays):
        return timedelta(seconds=delays[attempt - 1])
    return None


def _is_last_activity_attempt(next_retry_delay: timedelta | None) -> bool:
    if not activity.in_activity():
        return True
    info = activity.info()
    policy = info.retry_policy
    if policy is None or not policy.maximum_attempts or info.attempt >= policy.maximum_attempts:
        return True
    if info.schedule_to_close_timeout is None or next_retry_delay is None:
        return False
    return timezone.now() + next_retry_delay > info.scheduled_time + info.schedule_to_close_timeout


def _github_token_error(error: Exception, message: str, context: dict[str, Any]) -> ProcessTaskError:
    if isinstance(error, CredentialUnavailableError):
        return error
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, GitHubRateLimitError | GitHubEgressBudgetExhausted):
            retry_after = getattr(cause, "retry_after", None) or DEFAULT_GITHUB_RATE_LIMIT_BACKOFF_SECONDS
            return GitHubRateLimitedError(f"{message}; retrying in {retry_after}s", context, retry_after=retry_after)
        if isinstance(cause, requests.ConnectionError | requests.Timeout) or (
            isinstance(cause, GitHubIntegrationError) and cause.status_code is not None and cause.status_code >= 500
        ):
            retry_delay = _retry_delay(GITHUB_TOKEN_RETRY_DELAYS_SECONDS, current_activity_attempt())
            if _is_last_activity_attempt(retry_delay):
                return ProcessTaskTransientError(message, context, cause=error, capture=False)
            return GitHubTokenRetryError(message, context, cause=error, capture=False, next_retry_delay=retry_delay)
        cause = cause.__cause__
    return GitHubAuthenticationError(message, context, cause=error)


@StepTimer("github_credentials")
def _resolve_sandbox_github_token(
    ctx: TaskProcessingContext,
    *,
    task: Task,
    actor_user: Any,
    repository: str | None,
    has_repo: bool,
) -> str:
    """Decide which GitHub credential (if any) a fresh sandbox gets.

    A run that requested read-only access is resolved FIRST: a task whose team has GitHub
    connected can carry the team integration, so has_github_credentials is true for it. Resolved the
    other way around, the write-capable installation token would reach a run that asked for
    read-only. Repository selection does not grant write access. The read-only mint is best-effort
    (empty string on failure, never the full token). A fresh repo-less run can continue without
    GitHub when user auth needs reauthorization; a repo-backed run still fails because it cannot
    work without credentials.

    Everything else follows the attached integration, including a repo-less signals run: a scout or
    scout-chat task never gets one (`github_resolution_allowed` in `Task._build_task` refuses to
    resolve one, and `update_task` keeps it unattachable afterwards), while a report discussion gets
    one only after the create-time Desktop gate passed. So a repo-less run with no integration
    stays credential-less, and an entitled discussion can clone a private repository and push.
    """
    if (
        ctx.agent_egress_git_reads
        or (ctx.state or {}).get("agent_egress_git_reads")
        or ctx.github_api_read_access_requested
    ):
        return ""
    if ctx.github_read_access:
        github_token = get_readonly_github_token(ctx.team_id, repositories=ctx.repositories) or ""
        TaskRun.update_state_atomic(ctx.run_id, updates={"github_read_access_available": bool(github_token)})
        if github_token:
            log_with_activity_context("Read-only GitHub token minted for evidence gathering", run_id=ctx.run_id)
        else:
            emit_agent_log(ctx.run_id, "debug", "Read-only GitHub token unavailable, continuing without GitHub access")
        return github_token

    should_inject_github_token = ctx.has_github_credentials and (
        has_repo or ctx.github_user_integration_id is not None or ctx.github_integration_id is not None
    )
    if not should_inject_github_token:
        return ""
    try:
        return (
            get_sandbox_github_token(
                ctx.github_integration_id,
                run_id=ctx.run_id,
                state=ctx.state,
                task=task,
                actor_user=actor_user,
                github_user_integration_id=ctx.github_user_integration_id,
                repository=repository,
            )
            or ""
        )
    except ReauthorizationRequired as e:
        if not has_repo:
            _log_github_unavailable_without_repository(ctx.run_id)
            return ""
        # Expected user-actionable state — the acting user must re-link GitHub. Non-retryable and
        # kept out of the raw error stream (CredentialUnavailableError does not capture) so it does
        # not surface as error-tracking noise. Mirrors the refresh path in sandbox_credentials.py.
        raise CredentialUnavailableError(
            "GitHub user integration for this run requires reauthorization",
            {"github_integration_id": ctx.github_integration_id, "task_id": ctx.task_id},
            cause=e,
        )
    except Exception as e:
        raise _github_token_error(
            e,
            f"Failed to get GitHub token for integration {ctx.github_integration_id}",
            {"github_integration_id": ctx.github_integration_id, "task_id": ctx.task_id, "error": str(e)},
        )


def _log_github_unavailable_without_repository(run_id: str) -> None:
    emit_agent_log(run_id, "debug", "GitHub access is unavailable. Continuing because no repository was selected.")


def _resolve_sandbox_gitlab_token(ctx: TaskProcessingContext) -> str:
    """The token a GitLab run clones and pushes with, or an empty string for any other run.

    A repo-less run, such as a code-access-exempt Inbox chat, never gets one.
    """
    if ctx.repository_integration_id is None or not ctx.repositories:
        return ""
    error_context = {"repository_integration_id": ctx.repository_integration_id, "task_id": ctx.task_id}
    try:
        gitlab = GitLabIntegration(IntegrationManager.gitlab.token.get(ctx.team_id, ctx.repository_integration_id))
        # The agent holds the token, so only the connected project's access token may reach it.
        # Checked on every run, because the connection's token can be replaced after the task exists.
        if not gitlab.token_reaches_only_connected_project():
            raise CredentialUnavailableError(
                "The GitLab token is not the connected project's access token", error_context, cause=None
            )
        return gitlab.credentials.access_token().token
    except GitLabIntegrationError as e:
        if e.transient:
            raise ProcessTaskTransientError(
                "GitLab is unavailable while checking the task's token", error_context, cause=e
            )
        raise CredentialUnavailableError(
            "The GitLab connection for this task is missing or unusable", error_context, cause=e
        )
    except IntegrationNotFound as e:
        raise CredentialUnavailableError(
            "The GitLab connection for this task is missing or unusable", error_context, cause=e
        )
    except requests.RequestException as e:
        raise ProcessTaskTransientError("Couldn't reach GitLab to check the task's token", error_context, cause=e)


@StepTimer("load_task")
def _load_task(ctx: TaskProcessingContext) -> Task:
    try:
        task = Task.objects.select_related("created_by", "github_user_integration", "team").get(id=ctx.task_id)
    except Task.DoesNotExist as e:
        raise TaskNotFoundError(f"Task {ctx.task_id} not found", {"task_id": ctx.task_id}, cause=e)
    context_ownership_version = OwnershipVersion.raw(ctx.state)
    if context_ownership_version != task.ownership_version:
        raise TaskInvalidStateError(
            f"TaskRun {ctx.run_id} belongs to a previous task owner",
            {"task_id": ctx.task_id, "run_id": ctx.run_id},
            cause=RuntimeError(f"TaskRun {ctx.run_id} ownership version is stale"),
        )
    return task


def _get_image_source_label(
    *,
    has_repo: bool,
    provider: str | None,
    resume_snapshot_external_id: str | None,
    snapshot: SandboxSnapshot | None,
    custom_image_name: str | None = None,
) -> tuple[str, str]:
    if resume_snapshot_external_id:
        return "resume_snapshot", f"resume snapshot {resume_snapshot_external_id}"

    if snapshot is not None:
        external_id = snapshot.external_id or str(snapshot.id)
        return "repository_snapshot", f"repository snapshot {external_id}"

    if custom_image_name:
        return "custom_image", f"custom base image {custom_image_name}"

    if provider == "docker":
        return "docker_base_image", "local Docker sandbox image"

    if provider and provider.upper() in MODAL_LOCAL_BUILD_PROVIDERS:
        return "modal_local_build", "local Modal Dockerfile build"

    if settings.DEBUG and not has_repo:
        return "local_debug_build", "local debug sandbox image"

    return "base_image", "published sandbox base image"


def get_fresh_image_source_for_context(ctx: TaskProcessingContext) -> tuple[str, str]:
    """Image source and label for a sandbox provisioned fresh (no snapshot) from this context."""
    return _get_image_source_label(
        has_repo=ctx.repository is not None,
        provider=getattr(settings, "SANDBOX_PROVIDER", None),
        resume_snapshot_external_id=None,
        snapshot=None,
        custom_image_name=ctx.custom_image_name if ctx.use_modal_vm_sandbox else None,
    )


def _sandbox_image_kind(image_source: str, custom_image_name: str | None) -> str:
    if image_source == "resume_snapshot":
        return "resume_snapshot"
    if image_source == "repository_snapshot":
        return "repository_snapshot"
    if custom_image_name == DEV_STACK_IMAGE_NAME:
        return "dev_stack"
    if custom_image_name:
        return "custom"
    return "base"


@StepTimer("environment_variables")
def _build_environment_variables(
    ctx: TaskProcessingContext, task: Task, github_token: str, access_token: str, gitlab_token: str = ""
) -> dict[str, str]:
    environment_variables: dict[str, str] = {
        "POSTHOG_PERSONAL_API_KEY": access_token,
        "POSTHOG_API_URL": get_sandbox_api_url(),
        "POSTHOG_PROJECT_ID": str(ctx.team_id),
        "POSTHOG_TASK_ID": str(ctx.task_id),
        "POSTHOG_TASK_RUN_ID": str(ctx.run_id),
        "JWT_PUBLIC_KEY": get_sandbox_jwt_public_key(),
    }

    sandbox_environment = None
    profile = task.stored_profile
    if ctx.sandbox_environment_id and not (profile and profile.network.picked_environment_network_only):
        sandbox_environment = ctx.get_sandbox_environment()
        if sandbox_environment and sandbox_environment.environment_variables:
            safe_vars, skipped_keys = filter_user_sandbox_env_vars(sandbox_environment.environment_variables)
            environment_variables.update(safe_vars)

            log_with_activity_context(
                f"Applied {len(safe_vars)} sandbox environment variable(s) from '{sandbox_environment.name}'",
                run_id=ctx.run_id,
            )
            if skipped_keys:
                emit_agent_log(
                    ctx.run_id,
                    "debug",
                    f"Skipped reserved/blocked sandbox environment variable keys from '{sandbox_environment.name}': {', '.join(sorted(skipped_keys))}",
                )

    if (
        ctx.agent_egress_git_reads
        or (ctx.state or {}).get("agent_egress_git_reads") is True
        or ctx.github_api_read_access_requested
    ):
        environment_variables.pop("GITHUB_TOKEN", None)
        environment_variables.pop("GH_TOKEN", None)
    elif github_token:
        environment_variables["GITHUB_TOKEN"] = github_token
        environment_variables["GH_TOKEN"] = github_token
    if gitlab_token:
        # The agent reads these to push with plain git and open merge requests through the GitLab API.
        environment_variables["POSTHOG_GIT_PROVIDER"] = "gitlab"
        environment_variables["GITLAB_TOKEN"] = gitlab_token

    # BASH_ENV is intentionally NOT set in the container env: it's applied only to the
    # agent-server launch (see the sandbox services) so backend maintenance execs don't source
    # a script that a resume snapshot could control. It's blocked (constants.py) so a
    # user-supplied env var can't add it here.

    environment_variables.update(run_gateway_env_vars(ctx, task))
    environment_variables.update(mcp_exec_skills_env_vars(ctx))

    if settings.DEBUG or task.is_scout_experiment is True:
        # Pinned eval runs must not switch models after an overload.
        environment_variables["POSTHOG_DISABLE_MODEL_FALLBACK"] = "1"

    if ctx.agent_otel_telemetry_enabled and task.is_scout_experiment is not True:
        environment_variables.update(get_sandbox_otel_env_vars())

    if ctx.allowed_domains is not None:
        environment_variables.update(NETWORK_RESTRICTED_AGENT_ENV)

    environment_variables.update(get_git_identity_env_vars(task, ctx.state))

    run_state = parse_run_state(ctx.state)
    if run_state.resume_from_run_id:
        environment_variables["POSTHOG_RESUME_RUN_ID"] = run_state.resume_from_run_id
    elif run_state.same_run_resume:
        environment_variables["POSTHOG_RESUME_RUN_ID"] = str(ctx.run_id)
        if run_state.same_run_resume_idle:
            environment_variables["POSTHOG_RESUME_IDLE"] = "1"

    # Cloud wizard runs get a SEPARATE token, minted under the wizard's own OAuth app with the
    # wizard's scopes, so the wizard's access stays independent of the agent's sandbox token above.
    # The run_wizard activity reads it from POSTHOG_WIZARD_API_KEY in the sandbox env.
    if ctx.wizard_config is not None:
        environment_variables["POSTHOG_WIZARD_API_KEY"] = create_wizard_oauth_access_token(task)

    # The flag was evaluated once in get_task_processing_context; presence of
    # the mount-path env var is what gates the materialize activity in the workflow.
    if ctx.context_layer_enabled:
        environment_variables.update(
            context_layer_facade.sandbox_environment_variables(ctx.organization_id, ctx.team_id)
        )

    return environment_variables


def _emit_image_source_log(ctx: TaskProcessingContext, prepared: PrepareSandboxForRepositoryOutput) -> None:
    if prepared.image_source == "resume_snapshot":
        log_with_activity_context(f"Resuming environment from snapshot for {prepared.repository}", run_id=ctx.run_id)
    elif prepared.image_source == "repository_snapshot":
        log_with_activity_context(f"Found existing environment for {prepared.repository}", run_id=ctx.run_id)
    elif prepared.repository:
        log_with_activity_context(
            f"Creating environment from {prepared.image_source_label} for {prepared.repository}", run_id=ctx.run_id
        )
    else:
        log_with_activity_context(f"Creating environment from {prepared.image_source_label}", run_id=ctx.run_id)


def _build_sandbox_tags(
    ctx: TaskProcessingContext,
    prepared: PrepareSandboxForRepositoryOutput,
    use_vm_sandbox: bool,
) -> dict[str, str]:
    """Tags forwarded to the sandbox so it can be traced back when debugging.

    Tag values must be strings; None values are dropped so we don't emit empty tags.
    Hogland also caps each tag at 64 characters and truncates on its side.
    """
    workflow_prefix = (activity.info().workflow_id or "").removesuffix(f"-{ctx.task_id}-{ctx.run_id}")
    tags: dict[str, str | int | None] = {
        "task_id": ctx.task_id,
        "task_run_id": ctx.run_id,
        "origin_product": ctx.origin_product,
        "team_id": ctx.team_id,
        "workflow_label": re.sub(r"[^A-Za-z0-9_.-]", "-", workflow_prefix)[:63] if workflow_prefix else None,
        "image_source": prepared.image_source,
        "sandbox_runtime": "vm" if use_vm_sandbox else "gvisor",
    }
    return {key: str(value) for key, value in tags.items() if value is not None}


def _requested_sandbox_template(value: str | None) -> SandboxTemplate:
    """The template the run's state asks for. Unknown values and ``VM_BASE`` are fatal."""
    try:
        return parse_requested_sandbox_template(value)
    except ValueError as e:
        raise TaskInvalidStateError(
            f"Invalid sandbox template {value!r}",
            {"sandbox_template": value},
            cause=e,
        )


def _effective_sandbox_template(*, use_vm_sandbox: bool, requested: SandboxTemplate) -> SandboxTemplate:
    """VM routing forces ``VM_BASE``, which carries none of a custom template's tooling.

    Silently dropping the requested template would provision an agent without the
    libraries its task depends on, so the combination fails instead.
    """
    if not use_vm_sandbox:
        return requested
    if requested != SandboxTemplate.DEFAULT_BASE:
        raise TaskInvalidStateError(
            f"Sandbox template {requested.value!r} cannot run on the VM runtime",
            {"sandbox_template": requested.value},
            cause=ValueError("custom sandbox template on a VM-routed run"),
        )
    return SandboxTemplate.VM_BASE


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def prepare_sandbox_for_repository(input: PrepareSandboxForRepositoryInput) -> PrepareSandboxForRepositoryOutput:
    ctx = input.context

    with log_activity_execution(
        "prepare_sandbox_for_repository",
        **ctx.to_log_context(),
    ):
        has_repo = bool(ctx.repositories)
        repository = ctx.repository
        run_state = parse_run_state(ctx.state)
        sandbox_template = _requested_sandbox_template(run_state.sandbox_template)

        snapshot = None
        used_snapshot = False
        snapshot_source = "none"
        snapshot_mount_path: str | None = None
        # Repo-setup snapshots come from default-base sandboxes; restoring one would silently
        # drop a custom base image or a non-default template. Resume snapshots were taken from
        # this task's own sandbox.
        snapshot_integration_id = _repository_snapshot_integration_id(ctx, has_repo=has_repo)
        if (
            snapshot_integration_id is not None
            and sandbox_template == SandboxTemplate.DEFAULT_BASE
            and not ctx.agent_egress_observation_config
        ):
            with StepTimer(
                "snapshot_lookup",
                origin_product=ctx.origin_product,
                runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
            ) as snapshot_lookup_timer:
                snapshot = SandboxSnapshot.get_latest_snapshot_with_repos(snapshot_integration_id, ctx.repositories)
                used_snapshot = snapshot is not None
                snapshot_lookup_timer.set_used_snapshot(used_snapshot)
            if snapshot is not None:
                snapshot_source = "repository"
        elif not has_repo:
            log_with_activity_context("Creating environment without repository", run_id=ctx.run_id)

        task = _load_task(ctx)
        shallow_clone = not needs_full_history(task.origin_product)

        with StepTimer("resolve_actor"):
            actor_user = get_task_run_credential_user(task, ctx.state)
        credential_repository = repository or (ctx.repositories[0] if ctx.repositories else None)
        github_token = _resolve_sandbox_github_token(
            ctx, task=task, actor_user=actor_user, repository=credential_repository, has_repo=has_repo
        )
        gitlab_token = _resolve_sandbox_gitlab_token(ctx)

        try:
            with StepTimer("posthog_access_token"):
                access_token = create_oauth_access_token_for_run(task, ctx.state, run_id=ctx.run_id)
        except Exception as e:
            raise OAuthTokenError(
                f"Failed to create OAuth access token for task {ctx.task_id}",
                {"task_id": ctx.task_id, "error": str(e)},
                cause=e,
            )

        environment_variables = _build_environment_variables(ctx, task, github_token, access_token, gitlab_token)

        resume_snapshot_external_id = run_state.snapshot_external_id
        if resume_snapshot_external_id:
            if not run_state.resume_snapshot_is_usable():
                emit_agent_log(
                    ctx.run_id,
                    "debug",
                    "Previous session snapshot is unusable; resuming with a fresh sandbox",
                )
                resume_snapshot_external_id = None
            else:
                used_snapshot = True
                snapshot_source = "resume"
                snapshot_mount_path = run_state.resume_snapshot_mount_path()

        is_resume = bool(run_state.same_run_resume or run_state.resume_from_run_id)
        resume_mode = resume_mode_label(
            same_run_resume=run_state.same_run_resume,
            using_modal_snapshot=resume_snapshot_external_id is not None,
            from_import_run=run_state.resume_from_import_run,
        )
        resume_decision_log = (
            activity.logger.warning if is_resume and resume_mode == "neither" else activity.logger.info
        )
        resume_decision_log(
            "resume_decision",
            extra={
                "run_id": ctx.run_id,
                "resume_mode": resume_mode,
                "state_snapshot_external_id": run_state.snapshot_external_id,
                "effective_snapshot_external_id": resume_snapshot_external_id,
                "effective_snapshot_mount_path": snapshot_mount_path,
                "same_run_resume": run_state.same_run_resume,
                "same_run_resume_idle": run_state.same_run_resume_idle,
                "resume_from_run_id": run_state.resume_from_run_id,
                "posthog_resume_run_id_set": "POSTHOG_RESUME_RUN_ID" in environment_variables,
                "used_snapshot": used_snapshot,
            },
        )
        if is_resume:
            log_with_activity_context(
                f"Resume mode: same_run_resume={run_state.same_run_resume}, "
                f"resume_idle={run_state.same_run_resume_idle}, "
                f"resume_from_run_id={run_state.resume_from_run_id}, "
                f"using_modal_snapshot={resume_snapshot_external_id is not None}",
                run_id=ctx.run_id,
            )
            increment_resume_mode(resume_mode, origin_product=ctx.origin_product)

        provider = getattr(settings, "SANDBOX_PROVIDER", None)
        image_source, image_source_label = _get_image_source_label(
            has_repo=has_repo,
            provider=provider,
            resume_snapshot_external_id=resume_snapshot_external_id,
            snapshot=snapshot if not resume_snapshot_external_id else None,
            custom_image_name=ctx.custom_image_name if ctx.use_modal_vm_sandbox else None,
        )

        sandbox_class = get_sandbox_class_for_run_backend(ctx.sandbox_backend)
        return PrepareSandboxForRepositoryOutput(
            sandbox_name=get_sandbox_name_for_task(ctx.task_id),
            repository=repository,
            github_token=github_token,
            gitlab_token=gitlab_token,
            branch=ctx.branch,
            environment_variables=environment_variables,
            snapshot_id=str(snapshot.id) if snapshot and not resume_snapshot_external_id else None,
            snapshot_external_id=resume_snapshot_external_id,
            used_snapshot=used_snapshot,
            should_create_snapshot=not used_snapshot,
            shallow_clone=shallow_clone,
            image_source=image_source,
            image_source_label=image_source_label,
            snapshot_mount_path=snapshot_mount_path,
            snapshot_source=snapshot_source,
            sandbox_creation_timeout_seconds=sandbox_class.creation_timeout_seconds,
            sandbox_creation_cancellable=sandbox_class.supports_creation_cancellation,
        )


def _pin_governs_sandbox_agent(ctx: TaskProcessingContext, config: SandboxConfig, *, used_snapshot: bool) -> bool:
    if ctx.sandbox_backend == "hogland" or config.custom_image_name:
        return False
    return not used_snapshot or config.resume_snapshot_external_id is not None


def _sandbox_agent_version_state(
    run_id: str, sandbox: SandboxBase, version: str | None, *, compare_with_pin: bool
) -> dict[str, str | None]:
    expected = pinned_agent_version() if compare_with_pin else None
    if version is not None and expected is not None and version != expected:
        logger.warning(
            "Sandbox agent version differs from the pinned version",
            extra={
                "run_id": run_id,
                "sandbox_id": sandbox.id,
                "agent_version": version,
                "agent_version_expected": expected,
            },
        )

    return {"agent_version": version, "agent_version_expected": expected}


SANDBOX_CREATION_ATTEMPT_STATE_KEY = "sandbox_creation_attempt"


def _creation_attempt(info: activity.Info) -> dict[str, Any]:
    return {"workflow_run_id": info.workflow_run_id, "activity_id": info.activity_id, "attempt": info.attempt}


def _take_over_from_earlier_attempts(ctx: TaskProcessingContext) -> None:
    if not activity.in_activity() or activity.info().attempt == 1:
        return
    info = activity.info()
    TaskRun.update_state_atomic(ctx.run_id, updates={SANDBOX_CREATION_ATTEMPT_STATE_KEY: _creation_attempt(info)})
    abandoned = SandboxSession.objects.for_team(ctx.team_id).filter(
        task_run_id=UUID(ctx.run_id),
        ended_at__isnull=True,
        created_at__gte=info.scheduled_time,
        created_at__lt=info.started_time,
    )
    for sandbox_id in abandoned.values_list("sandbox_id", flat=True):
        logger.info(
            "sandbox_creation_discarding_abandoned_sandbox", extra={"run_id": ctx.run_id, "sandbox_id": sandbox_id}
        )
        cleanup_sandbox_now(CleanupSandboxInput(sandbox_id=sandbox_id, run_id=ctx.run_id))
    tear_down_earlier_attempts(
        team_id=ctx.team_id, run_id=ctx.run_id, since=info.scheduled_time, before=info.started_time
    )


def _raise_if_attempt_stale(
    ctx: TaskProcessingContext, sandbox_id: str | None, state: dict[str, Any] | None = None
) -> None:
    if not activity.in_activity():
        return
    info = activity.info()
    if state is None:
        state = TaskRun.objects.only("state").get(id=ctx.run_id).state or {}
    latest = state.get(SANDBOX_CREATION_ATTEMPT_STATE_KEY) or {}
    superseded = (
        latest.get("workflow_run_id") == info.workflow_run_id
        and latest.get("activity_id") == info.activity_id
        and latest.get("attempt", 0) > info.attempt
    )
    timed_out = (
        info.start_to_close_timeout is not None and timezone.now() >= info.started_time + info.start_to_close_timeout
    )
    cancelled = activity.is_cancelled()
    if not (superseded or timed_out or cancelled):
        return
    context = {"run_id": ctx.run_id, **({"sandbox_id": sandbox_id} if sandbox_id else {})}
    logger.info(
        "sandbox_creation_attempt_timed_out", extra={**context, "superseded": superseded, "cancelled": cancelled}
    )
    raise SandboxCreationAttemptTimedOutError(context)


def _publish_attempt(
    ctx: TaskProcessingContext,
    sandbox_id: str,
    run_metadata: dict[str, str | None],
    replaced_state: dict[str, Any],
    state: dict[str, Any],
) -> None:
    _raise_if_attempt_stale(ctx, sandbox_id, state)
    replaced_state.update({key: state.get(key) for key in (*SANDBOX_CONNECTION_STATE_KEYS, *run_metadata)})
    for key, value in run_metadata.items():
        if value is None:
            state.pop(key, None)
        else:
            state[key] = value


def _discard_own_sandbox(
    ctx: TaskProcessingContext, sandbox: SandboxBase, provisioning_id: UUID, replaced_state: dict[str, Any]
) -> None:
    try:
        sandbox.destroy()
    except Exception:
        activity.logger.warning(
            "Failed to destroy sandbox after provisioning failure", extra={"sandbox_id": sandbox.id}
        )
    else:
        finish_provisioning_attempt(provisioning_id)
    finally:
        close_sandbox_session(sandbox.id, reason=SandboxSession.EndedReason.CLEANUP)
        TaskRun.clear_sandbox_connection_state_atomic(ctx.run_id, sandbox.id, restore=replaced_state)


@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def _create_sandbox_for_repository(input: CreateSandboxForRepositoryInput) -> CreateSandboxForRepositoryOutput:
    ctx = input.context
    prepared = input.prepared

    with log_activity_execution(
        "create_sandbox_for_repository",
        image_source=prepared.image_source,
        **ctx.to_log_context(),
    ):
        _take_over_from_earlier_attempts(ctx)
        with StepTimer("organization_execution_check"):
            check_organization_execution(ctx.team_id)
        if not (ctx.state or {}).get("await_user_message"):
            task = _load_task(ctx)
            if reason := get_compute_quota_denial_reason(task):
                raise ComputeBillingLimitError(
                    {"team_id": ctx.team_id, "task_id": ctx.task_id, "run_id": ctx.run_id}, reason
                )
            # Not atomic: open_sandbox_session re-checks under the active-session locks after the
            # create, so the loser of a race between two starts destroys the box it just provisioned.
            enforce_active_session_cap(
                origin_product=task.origin_product,
                organization_id=task.team.organization_id,
                created_by_id=task.created_by_id,
                run_id=ctx.run_id,
                context={"team_id": ctx.team_id, "task_id": ctx.task_id, "run_id": ctx.run_id},
                signal_report_id=task.signal_report_id,
                task_id=task.id,
            )
        _emit_image_source_log(ctx, prepared)
        log_with_activity_context(
            f"Provisioning sandbox from {prepared.image_source_label} (image build may take a few minutes on first run)",
            run_id=ctx.run_id,
        )

        # The VM template bakes in Docker (and forces the VM runtime), so the agent
        # can run nested containers; the default template has neither.
        use_vm_sandbox = ctx.use_modal_vm_sandbox
        resource_overrides = ctx.sandbox_resource_overrides()
        # Read from the run context, not the prepare output: a prepare activity claimed by an
        # older worker during a rolling deploy would hand over an output without the template.
        template = _effective_sandbox_template(
            use_vm_sandbox=use_vm_sandbox,
            requested=_requested_sandbox_template(parse_run_state(ctx.state).sandbox_template),
        )
        config = SandboxConfig(
            name=prepared.sandbox_name,
            template=template,
            workload=workload_for_origin_product(ctx.origin_product),
            custom_image_name=ctx.custom_image_name if use_vm_sandbox else None,
            environment_variables=prepared.environment_variables,
            snapshot_id=prepared.snapshot_id,
            resume_snapshot_external_id=prepared.snapshot_external_id,
            snapshot_mount_path=prepared.snapshot_mount_path,
            snapshot_source=prepared.snapshot_source,
            metadata=_build_sandbox_tags(ctx, prepared, use_vm_sandbox),
            vm_runtime=use_vm_sandbox,
            agent_egress_observation=bool(ctx.agent_egress_observation_config),
            agent_egress_resume=ctx.agent_egress_enrollment_enabled
            and ctx.agent_egress_maintain_for_run
            and ctx.is_snapshot_resume,
            use_hotplug_golden=ctx.use_hogland_hotplug_golden,
            **resource_overrides,
        )

        # Request a small slice and let the box burst up to the configured size. Burstable by
        # default, but the per-run state can opt out to pin a fixed-size box (request == limit).
        # The decision is captured once in the context at workflow start, so it's stable across
        # activity retries.
        # Hogland reserves request == limit (no bursting); recording the burstable
        # floor would misprice its reserved capacity 8-16x in the usage ledger.
        if ctx.burstable_sandbox_resources_enabled and ctx.sandbox_backend != "hogland":
            config.burstable_resources = True
            log_with_activity_context(
                f"Burstable resources enabled: requesting {config.effective_cpu_request_cores} CPU / "
                f"{config.effective_memory_request_mb} MiB, bursting up to {config.cpu_cores} CPU / "
                f"{int(config.memory_gb * 1024)} MiB",
                run_id=ctx.run_id,
            )

        runtime = sandbox_runtime_label(use_vm_sandbox)
        sandbox_backend = ctx.sandbox_backend if ctx.sandbox_backend != "modal" else modal_sandbox_backend_label()
        _apply_modal_network_policy(config, ctx, use_vm_sandbox=use_vm_sandbox)
        if config.outbound_domain_allowlist is not None:
            log_with_activity_context(
                f"Requesting Modal network enforcement for {len(config.outbound_domain_allowlist)} domains",
                run_id=ctx.run_id,
            )

        sandbox_class = get_sandbox_class_for_run_backend(ctx.sandbox_backend)
        _raise_if_attempt_stale(ctx, None)
        replaced_state: dict[str, Any] = {}
        provisioning = start_provisioning_attempt(
            team_id=ctx.team_id, run_id=ctx.run_id, sandbox_backend=ctx.sandbox_backend
        )
        config.metadata = {**(config.metadata or {}), PROVISIONING_ATTEMPT_TAG: str(provisioning.id)}
        try:
            with StepTimer(
                "sandbox_creation",
                used_snapshot=prepared.used_snapshot,
                origin_product=ctx.origin_product,
                runtime=runtime,
                sandbox_backend=sandbox_backend,
            ) as sandbox_creation_timer:
                sandbox = sandbox_class.create(config)
                # The provider's TTL clock starts here — the usage ledger anchors its
                # kill deadline on this boundary, not on when the row is opened below.
                sandbox_created_at = timezone.now()
                actual_used_snapshot = bool(
                    (prepared.snapshot_external_id or prepared.snapshot_id) and sandbox.config.snapshot_restored
                )
                if _prewarmed_resume_needs_fresh_agent(
                    ctx,
                    prepared,
                    sandbox,
                    used_snapshot=actual_used_snapshot,
                ):
                    emit_agent_log(
                        ctx.run_id,
                        "debug",
                        "Resume snapshot uses an older agent; provisioning a fresh sandbox before prewarming",
                    )
                    sandbox.destroy()
                    config.snapshot_id = None
                    config.resume_snapshot_external_id = None
                    config.snapshot_mount_path = None
                    config.snapshot_source = "none"
                    config.snapshot_restored = False
                    config.image_fallback = None
                    sandbox = sandbox_class.create(config)
                    sandbox_created_at = timezone.now()
                    actual_used_snapshot = False
                sandbox_creation_timer.set_used_snapshot(actual_used_snapshot)
        except Exception:
            if config.outbound_domain_allowlist is not None:
                record_network_enforcement(
                    "sandbox_creation_with_policy_request", runtime, "modal_requested", "failure"
                )
            raise
        custom_image_fallback_reason: str | None = None
        try:
            record_provisioned_sandbox(provisioning, sandbox.id)
            if config.outbound_domain_allowlist is not None:
                log_with_activity_context("Modal sandbox created with network policy requested", run_id=ctx.run_id)
                record_network_enforcement(
                    "sandbox_creation_with_policy_request", runtime, "modal_requested", "success"
                )
            connection = prepare_sandbox_connection(sandbox)
            if not connection.housekeeping.cpu_billing_sampler_started:
                activity.logger.warning("Failed to start sandbox CPU billing sampler", extra={"sandbox_id": sandbox.id})
            if sandbox.config.image_fallback:
                emit_agent_log(
                    ctx.run_id,
                    "warn",
                    f"Sandbox image downgraded: {sandbox.config.image_fallback}",
                )
            if sandbox.launch_dev_stack_bootstrap():
                log_with_activity_context(
                    "Warming the prebaked dev stack in the background (compose host aliases + dockerd)",
                    run_id=ctx.run_id,
                )
            create_ms = sandbox_creation_timer.elapsed_ms
            snapshot_outcome = (
                "used" if actual_used_snapshot else "fresh" if prepared.snapshot_source == "none" else "fallback"
            )
            increment_snapshot_usage(actual_used_snapshot, snapshot_source=prepared.snapshot_source)
            increment_snapshot_restore(prepared.snapshot_source, snapshot_outcome)

            record_sandbox_created(
                runtime,
                _sandbox_image_kind(prepared.image_source, config.custom_image_name),
                sandbox.config.image_fallback is not None,
                create_ms,
                sandbox_backend=sandbox_backend,
            )

            run_metadata = _sandbox_agent_version_state(
                ctx.run_id,
                sandbox,
                connection.housekeeping.agent_version,
                compare_with_pin=_pin_governs_sandbox_agent(ctx, config, used_snapshot=actual_used_snapshot),
            )
            if (
                config.custom_image_name
                and (ctx.state or {}).get("custom_image_id")
                and not (ctx.state or {}).get(CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY)
                and (sandbox.config.image_fallback or "").endswith("-> base image")
            ):
                custom_image_fallback_reason = "boot_failed"
                run_metadata[CUSTOM_IMAGE_FALLBACK_REASON_STATE_KEY] = custom_image_fallback_reason
            credentials = connection.credentials
            with StepTimer(
                "persist_sandbox_connection",
                origin_product=ctx.origin_product,
                runtime=runtime,
                used_snapshot=actual_used_snapshot,
            ):
                jwt_kid = persist_sandbox_connection(
                    run_id=ctx.run_id,
                    sandbox=sandbox,
                    credentials=credentials,
                    sandbox_created_at=sandbox_created_at,
                    task_runtime=ctx.task_runtime,
                    sandbox_backend=ctx.sandbox_backend if ctx.sandbox_backend != "modal" else None,
                    housekeeping=connection.housekeeping,
                    before_publish=functools.partial(_publish_attempt, ctx, sandbox.id, run_metadata, replaced_state),
                )

            # Every agent-server launch path runs after this activity returns, so the agent cannot
            # observe or race a half-written memory directory.
            if ctx.persist_agent_memory_enabled and ctx.task_created_by_id is not None:
                with StepTimer("agent_memory_restore"):
                    restore_agent_memory_into_sandbox(
                        sandbox,
                        run_id=ctx.run_id,
                        team_id=ctx.team_id,
                        user_id=ctx.task_created_by_id,
                        identity=MemoryEventIdentity(
                            distinct_id=ctx.distinct_id, organization_id=ctx.organization_id, team_uuid=ctx.team_uuid
                        ),
                    )
            _raise_if_attempt_stale(ctx, sandbox.id)
            finish_provisioning_attempt(provisioning.id)
        except Exception:
            _discard_own_sandbox(ctx, sandbox, provisioning.id, replaced_state)
            raise

        log_with_activity_context(f"Sandbox provisioned: {sandbox.id}", run_id=ctx.run_id)
        activity.logger.info(f"Created sandbox {sandbox.id} (used_snapshot={actual_used_snapshot})")

        return CreateSandboxForRepositoryOutput(
            sandbox_id=sandbox.id,
            sandbox_url=credentials.url,
            connect_token=credentials.token,
            used_snapshot=actual_used_snapshot,
            create_ms=create_ms,
            ttl_expires_at=(sandbox_created_at + timedelta(seconds=sandbox.config.ttl_seconds)).isoformat(),
            jwt_kid=jwt_kid,
            dev_stack_preview_sized=ctx.dev_stack_preview_enabled,
            custom_image_fallback_reason=custom_image_fallback_reason,
        )


@activity.defn
async def create_sandbox_for_repository(input: CreateSandboxForRepositoryInput) -> CreateSandboxForRepositoryOutput:
    sandbox_class = get_sandbox_class_for_run_backend(input.context.sandbox_backend)
    if not sandbox_class.supports_creation_cancellation:
        return await _create_sandbox_for_repository(input)

    cancel_event = threading.Event()
    creation_after_cancellation: CreateSandboxForRepositoryOutput | None = None
    cancellation: asyncio.CancelledError | None = None

    with sandbox_class.creation_cancellation_scope(cancel_event):
        creation_task = asyncio.create_task(_create_sandbox_for_repository(input))
        try:
            while True:
                activity.heartbeat()
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(creation_task), timeout=SANDBOX_CREATION_HEARTBEAT_SECONDS
                    )
                except TimeoutError:
                    continue
        except asyncio.CancelledError as error:
            cancellation = error
            cancel_event.set()
            # sync_to_async cannot stop its worker thread, so wait for the provider operation
            # to exit before Temporal can retry this activity against the same sandbox name.
            try:
                creation_after_cancellation = await asyncio.wait_for(
                    asyncio.shield(creation_task), timeout=SANDBOX_CREATION_CANCELLATION_WAIT_SECONDS
                )
            except TimeoutError:
                logger.exception(
                    "sandbox_creation_cancellation_wait_timed_out",
                    extra={"run_id": input.context.run_id},
                )
            except Exception as error:
                logger.debug(
                    "sandbox_creation_stopped_after_cancellation",
                    extra={"run_id": input.context.run_id, "error_type": type(error).__name__},
                )

    if creation_after_cancellation is not None:
        sandbox = await asyncio.to_thread(
            get_sandbox_class_for_sandbox_id(creation_after_cancellation.sandbox_id).get_by_id,
            creation_after_cancellation.sandbox_id,
        )
        try:
            await asyncio.to_thread(sandbox.destroy)
        except Exception:
            await asyncio.to_thread(
                functools.partial(
                    start_provisioning_attempt,
                    team_id=input.context.team_id,
                    run_id=input.context.run_id,
                    sandbox_backend=input.context.sandbox_backend,
                    sandbox_id=creation_after_cancellation.sandbox_id,
                )
            )
            raise
        finally:
            await asyncio.to_thread(
                close_sandbox_session,
                creation_after_cancellation.sandbox_id,
                reason=SandboxSession.EndedReason.CLEANUP,
            )
            await asyncio.to_thread(
                TaskRun.clear_sandbox_connection_state_atomic,
                input.context.run_id,
                creation_after_cancellation.sandbox_id,
            )

    assert cancellation is not None
    raise cancellation


def _redact_clone_output(output: str, *tokens: str | None) -> str:
    for token in tokens:
        if token:
            output = output.replace(token, "<redacted>")
    return redact_sandbox_command(output)[:500]


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def clone_repository_in_sandbox(input: CloneRepositoryInSandboxInput) -> CloneRepositoryInSandboxOutput:
    ctx = input.context
    blobless_clone = needs_full_history(ctx.origin_product)

    with log_activity_execution(
        "clone_repository_in_sandbox",
        sandbox_id=input.sandbox_id,
        blobless_clone=blobless_clone,
        **ctx.to_log_context(),
    ):
        log_with_activity_context(f"Cloning {input.repository} into sandbox", run_id=ctx.run_id)
        sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
        github_token = input.github_token
        if activity.info().attempt > 1:
            github_token = _reresolve_sandbox_github_token(ctx, input.repository)
            if input.github_token and not github_token:
                raise RepositoryCloneError(
                    f"Could not refresh the GitHub token before retrying the clone of {input.repository}",
                    {
                        "repository": input.repository,
                        "sandbox_id": input.sandbox_id,
                        "attempt": activity.info().attempt,
                    },
                    cause=RuntimeError("GitHub token refresh returned no token"),
                    next_retry_delay=_clone_retry_delay(activity.info().attempt),
                )

        state = parse_run_state(ctx.state)
        is_resume = bool(state.resume_from_run_id or state.same_run_resume)

        with StepTimer(
            "repository_clone",
            used_snapshot=False,
            origin_product=ctx.origin_product,
            runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
        ) as clone_timer:
            clone_result = sandbox.clone_repository(
                input.repository,
                github_token=github_token,
                shallow=input.shallow_clone,
                branch=ctx.branch if is_resume else None,
                blobless=blobless_clone,
                baked_repo_clone=ctx.baked_repo_clone_enabled,
                gitlab_token=input.gitlab_token,
            )

            if is_resume and ctx.branch and _is_missing_remote_branch_clone_error(clone_result):
                emit_agent_log(
                    ctx.run_id,
                    "debug",
                    f"Resume branch {ctx.branch} is unavailable; cloning the repository default branch so the agent can continue from its preserved conversation",
                )
                clone_result = sandbox.clone_repository(
                    input.repository,
                    github_token=github_token,
                    shallow=input.shallow_clone,
                    branch=None,
                    blobless=blobless_clone,
                    baked_repo_clone=ctx.baked_repo_clone_enabled,
                    gitlab_token=input.gitlab_token,
                )

            if clone_result.exit_code != 0:
                stderr = _redact_clone_output(clone_result.stderr, github_token, input.gitlab_token)
                stdout = _redact_clone_output(clone_result.stdout, github_token, input.gitlab_token)
                execution_error = (
                    _redact_clone_output(clone_result.error, github_token, input.gitlab_token)
                    if clone_result.error
                    else None
                )
                error_context = {
                    "repository": input.repository,
                    "sandbox_id": input.sandbox_id,
                    "exit_code": clone_result.exit_code,
                    "has_github_token": bool(github_token),
                    "stderr": stderr,
                    "stdout": stdout,
                    "error": execution_error,
                }
                logger.warning(
                    "repository_clone_failed",
                    extra={
                        **ctx.to_log_context(),
                        **error_context,
                        "blobless_clone": blobless_clone,
                        "shallow_clone": input.shallow_clone,
                    },
                )
                retry_delay = _clone_retry_delay(activity.info().attempt)
                if _is_egress_capacity_clone_error(clone_result):
                    capacity_delay = (
                        _retry_delay(EGRESS_CAPACITY_RETRY_DELAYS_SECONDS, activity.info().attempt) or retry_delay
                    )
                    raise RepositoryCloneError(
                        f"Could not clone {input.repository}: the Git egress proxy is at capacity",
                        error_context,
                        cause=RuntimeError("Git egress transfer capacity refused the clone"),
                        next_retry_delay=capacity_delay,
                    )
                if _is_repository_access_denied_clone_error(clone_result):
                    installation = _installation_behind_sandbox_token(ctx) if github_token else None
                    installation_unavailable = installation is not None and installation.installation_unavailable()
                    _log_repository_clone_denied(ctx, input.repository, stderr, confirmed=installation_unavailable)
                    if installation_unavailable:
                        raise RepositoryAccessError(
                            f"Could not clone {input.repository}: the GitHub app installation is unavailable. "
                            "Check the app installation and try again.",
                            error_context,
                        )
                    if installation is not None:
                        forget_cached_github_tokens(installation, ctx.repositories)
                    raise RepositoryCloneError(
                        f"Could not clone {input.repository}: GitHub rejected the repository credentials",
                        error_context,
                        cause=RuntimeError(stderr[:200] or "GitHub denied access"),
                        next_retry_delay=retry_delay,
                    )

                error_output = stderr or stdout or execution_error or "No output captured"
                raise RepositoryCloneError(
                    f"Could not clone {input.repository} (git exited with code {clone_result.exit_code})",
                    error_context,
                    cause=RuntimeError(error_output[:200]),
                    next_retry_delay=retry_delay,
                )

        if github_token != input.github_token:
            with sandbox_credential_lock(sandbox.id) as acquired:
                applied = acquired and apply_github_credentials_to_sandbox(sandbox, [input.repository], github_token)
            if not applied:
                logger.warning(
                    "refreshed_github_token_not_applied",
                    extra={
                        "run_id": ctx.run_id,
                        "repository": input.repository,
                        "sandbox_id": sandbox.id,
                        "lock_acquired": acquired,
                    },
                )

        clone_phases = parse_clone_phases(clone_result.stdout)
        if clone_phases is not None:
            record_repository_clone_phases_ms(
                clone_phases.mode,
                {"fetch": clone_phases.fetch_ms, "checkout": clone_phases.checkout_ms},
                origin_product=ctx.origin_product,
                runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
            )

        # A fresh single-repository run checks its requested branch out in the next
        # activity. Resumes clone that branch directly, and multi-repo runs do not run
        # the checkout activity, so prepare them here once their final source exists.
        will_checkout_later = len(ctx.repositories) == 1 and bool(ctx.branch) and not is_resume
        if not will_checkout_later:
            _prepare_posthog_desktop_cloud_task(ctx, sandbox, input.repository)

        return CloneRepositoryInSandboxOutput(clone_ms=clone_timer.elapsed_ms)


def _clone_retry_delay(attempt: int) -> timedelta | None:
    return _retry_delay(REPOSITORY_CLONE_RETRY_DELAYS_SECONDS, attempt)


def _log_repository_clone_denied(ctx: TaskProcessingContext, repository: str, stderr: str, *, confirmed: bool) -> None:
    log_with_activity_context(
        "repository_clone_denied",
        run_id=ctx.run_id,
        repository=repository,
        origin_product=ctx.origin_product,
        denial_confirmed=confirmed,
        stderr=stderr,
    )


def _reresolve_sandbox_github_token(ctx: TaskProcessingContext, repository: str) -> str:
    task = _load_task(ctx)
    actor_user = get_task_run_credential_user(task, ctx.state)
    return _resolve_sandbox_github_token(ctx, task=task, actor_user=actor_user, repository=repository, has_repo=True)


def _installation_behind_sandbox_token(ctx: TaskProcessingContext) -> GitHubIntegration | None:
    if ctx.github_read_access:
        return resolve_readonly_github_integration(ctx.team_id, include_unavailable=True)
    if ctx.github_integration_id is None:
        return None
    if get_pr_authorship_mode(_load_task(ctx), ctx.state) != PrAuthorshipMode.BOT:
        return None
    return resolve_installation_github_integration(ctx.team_id, ctx.github_integration_id)


def _is_repository_access_denied_clone_error(result: ExecutionResult) -> bool:
    if result.exit_code == 0:
        return False

    # Git asks for a username when GitHub answers 401, which is how GitHub hides a private
    # repository from a request without a usable token.
    output = f"{result.stdout}\n{result.stderr}".casefold()
    # A repository-not-found response can be transient, so leave it to the bounded clone retry policy.
    return "could not read username" in output or "authentication failed for" in output


def _is_egress_capacity_clone_error(result: ExecutionResult) -> bool:
    """The Git egress proxy refused the transfer because its transfer slots were full."""
    if result.exit_code == 0:
        return False

    output = f"{result.stdout}\n{result.stderr}".casefold()
    # curl reports "The requested URL returned error: 429"; HTTP/2 git reports "HTTP 429".
    return "returned error: 429" in output or "http 429" in output


def _is_missing_remote_branch_clone_error(result: ExecutionResult) -> bool:
    if result.exit_code == 0:
        return False

    output = f"{result.stdout}\n{result.stderr}".casefold()
    return (
        "could not find remote branch" in output
        or ("remote branch" in output and "not found in upstream origin" in output)
        or "couldn't find remote ref" in output
    )


@activity.defn
@asyncify
@posthoganalytics.scoped(fresh=True, capture_exceptions=False)
def checkout_branch_in_sandbox(input: CheckoutBranchInSandboxInput) -> CheckoutBranchInSandboxOutput:
    ctx = input.context

    with log_activity_execution(
        "checkout_branch_in_sandbox",
        sandbox_id=input.sandbox_id,
        branch=input.branch,
        **ctx.to_log_context(),
    ):
        log_with_activity_context(f"Checking out branch {input.branch}", run_id=ctx.run_id)
        sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)

        repo_path = sandbox_repo_path(input.repository)

        if input.used_snapshot and input.github_token:
            update_remote = (
                f"cd {shlex.quote(repo_path)} && "
                f"git remote set-url origin https://x-access-token:{shlex.quote(input.github_token)}@github.com/{shlex.quote(input.repository)}.git"
            )
            update_result = sandbox.execute(update_remote, timeout_seconds=30)
            if update_result.exit_code != 0:
                logger.warning(
                    "Failed to update remote URL for snapshot",
                    extra={"branch": input.branch, "stderr": update_result.stderr},
                )

        branch = shlex.quote(input.branch)
        branch_ref = shlex.quote(f"refs/heads/{input.branch}")
        remote_branch_check = f"cd {shlex.quote(repo_path)} && git ls-remote --exit-code --heads origin {branch_ref}"
        remote_branch_result = sandbox.execute(remote_branch_check, timeout_seconds=30)

        if remote_branch_result.exit_code == 0:
            depth_flag = f" --depth {shlex.quote('1')}" if input.shallow_clone else ""
            checkout_command = (
                f"cd {shlex.quote(repo_path)} && "
                f"git fetch{depth_flag} origin -- {branch} && "
                f"git checkout -B {branch} FETCH_HEAD"
            )
        elif remote_branch_result.exit_code == 2:
            if input.used_snapshot:
                depth_flag = f" --depth {shlex.quote('1')}" if input.shallow_clone else ""
                checkout_command = (
                    f"cd {shlex.quote(repo_path)} && "
                    f"git fetch{depth_flag} origin -- HEAD && "
                    f"git checkout -B {branch} FETCH_HEAD"
                )
            else:
                checkout_command = f"cd {shlex.quote(repo_path)} && git checkout -B {branch} HEAD"
        else:
            logger.warning(
                "Failed to check whether remote branch exists",
                extra={"branch": input.branch, "stderr": remote_branch_result.stderr},
            )
            raise RuntimeError(f"Failed to check whether branch {input.branch} exists")

        with StepTimer(
            "branch_checkout",
            used_snapshot=input.used_snapshot,
            origin_product=ctx.origin_product,
            runtime=sandbox_runtime_label(ctx.use_modal_vm_sandbox),
        ) as checkout_timer:
            result = sandbox.execute(checkout_command, timeout_seconds=5 * 60)

        if result.exit_code != 0:
            logger.warning("Branch checkout failed", extra={"branch": input.branch, "stderr": result.stderr})
            raise RuntimeError(f"Failed to checkout branch {input.branch}")

        _prepare_posthog_desktop_cloud_task(ctx, sandbox, input.repository)

        return CheckoutBranchInSandboxOutput(checkout_ms=checkout_timer.elapsed_ms)


@activity.defn
@asyncify
def restore_sandbox_connection_state(input: RestoreSandboxConnectionStateInput) -> None:
    """Point the run's persisted connection state back at a sandbox it already had.

    Creating a replacement sandbox publishes its connection details immediately, so an
    abandoned replacement would otherwise leave every later follow-up addressing a sandbox
    that no longer exists while the original is still serving the run.
    """
    updates: dict[str, Any] = {
        "sandbox_id": input.sandbox_id,
        "sandbox_url": input.sandbox_url,
    }
    remove_keys = [] if input.connect_token else ["sandbox_connect_token"]
    if input.connect_token:
        updates["sandbox_connect_token"] = input.connect_token
    # The signing key id belongs to the same set as the handle it authenticates —
    # clear_sandbox_connection_state_atomic drops all four together. Leaving the
    # replacement's behind would sign tokens the restored sandbox does not trust.
    if input.jwt_kid:
        updates[SANDBOX_JWT_STATE_KID_KEY] = input.jwt_kid
    else:
        remove_keys.append(SANDBOX_JWT_STATE_KID_KEY)
    TaskRun.update_state_atomic(input.run_id, updates=updates, remove_keys=remove_keys)
    activity.logger.info(
        "restored sandbox connection state",
        extra={"run_id": input.run_id, "sandbox_id": input.sandbox_id},
    )


@activity.defn
@asyncify
def inject_fresh_tokens_on_resume(input: InjectFreshTokensOnResumeInput) -> None:
    """Refresh credentials inside a sandbox that was restored from a snapshot.

    Modal secrets deliver fresh ``GITHUB_TOKEN`` / ``POSTHOG_PERSONAL_API_KEY``
    env vars to the new sandbox process, but the snapshotted filesystem can
    still carry stale tokens that Modal does not own. In particular the
    previous run's ``.git/config`` embeds ``x-access-token:<OLD_TOKEN>`` in
    its remote URL, so ``git fetch``/``push`` would use the expired token
    until the remote URL is rewritten.

    This activity always fetches fresh tokens (rather than trusting whatever
    the workflow previously cached in its inputs) and persists them to the
    in-sandbox locations that Modal secrets cannot refresh. A restored snapshot
    can still contain stale GitHub credentials, so this activity strips them
    before it resolves or applies credentials for this run.
    """
    ctx = input.context

    if (
        ctx.agent_egress_git_reads
        or (ctx.state or {}).get("agent_egress_git_reads") is True
        or ctx.github_api_read_access_requested
    ):
        raise ValueError("Git egress does not support snapshot resume")

    with log_activity_execution(
        "inject_fresh_tokens_on_resume",
        sandbox_id=input.sandbox_id,
        **ctx.to_log_context(),
    ):
        task = _load_task(ctx)
        sandbox = get_sandbox_class_for_sandbox_id(input.sandbox_id).get_by_id(input.sandbox_id)
        if not clear_github_env_from_gitlab_sandbox(sandbox):
            raise ResumeSnapshotCredentialScrubError(ctx.run_id, input.sandbox_id)

        actor_user = get_task_run_credential_user(task, ctx.state)
        github_token = ""
        has_repository = bool(ctx.repositories or input.repository)
        if ctx.github_read_access:
            # Same priority rule as fresh provisioning (_resolve_sandbox_github_token): a
            # read-only run must never regain the write-capable token on resume, cloned repos or
            # not. Best-effort, since an empty token just leaves the sandbox without GitHub access.
            github_token = get_readonly_github_token(ctx.team_id, repositories=ctx.repositories) or ""
        elif ctx.has_github_credentials:
            try:
                github_token = (
                    get_sandbox_github_token(
                        ctx.github_integration_id,
                        run_id=ctx.run_id,
                        state=ctx.state,
                        task=task,
                        actor_user=actor_user,
                        github_user_integration_id=ctx.github_user_integration_id,
                        repository=input.repository,
                    )
                    or ""
                )
            except ReauthorizationRequired as e:
                if has_repository:
                    raise CredentialUnavailableError(
                        "GitHub user integration for this run requires reauthorization",
                        {"github_integration_id": ctx.github_integration_id, "task_id": ctx.task_id},
                        cause=e,
                    )
                _log_github_unavailable_without_repository(ctx.run_id)
            except Exception as e:
                raise _github_token_error(
                    e,
                    f"Failed to refresh GitHub token for integration {ctx.github_integration_id}",
                    {
                        "github_integration_id": ctx.github_integration_id,
                        "task_id": ctx.task_id,
                        "error": str(e),
                    },
                )

        try:
            access_token = create_oauth_access_token_for_run(task, ctx.state, run_id=ctx.run_id)
        except Exception as e:
            raise OAuthTokenError(
                f"Failed to refresh OAuth access token for task {ctx.task_id}",
                {"task_id": ctx.task_id, "error": str(e)},
                cause=e,
            )

        # Every clone embeds the token in its own `origin`, so a multi-repository run has to rewrite
        # each of them or the secondary checkouts keep the snapshot's expired token.
        gitlab_token = _resolve_sandbox_gitlab_token(ctx)
        for repository in ctx.repositories or ([input.repository] if input.repository else []):
            set_git_remote_token(sandbox, repository, github_token or None, gitlab_token=gitlab_token or None)

        # Replace both credential domains even when resolution returns no token,
        # so revoked credentials cannot survive in a resumed filesystem snapshot.
        if not replace_sandbox_credentials(sandbox, github_token or None, access_token or None):
            raise RuntimeError("Failed to replace resumed sandbox credentials")

        log_with_activity_context("Refreshed sandbox credentials after resume", run_id=ctx.run_id)


@activity.defn
@asyncify
def invalidate_resume_snapshot(input: InvalidateResumeSnapshotInput) -> None:
    """Drop the resume snapshot from the run state after a failed restore, so retries and
    future runs of the task (which carry the previous run's snapshot) stop resuming from it."""
    with log_activity_execution(
        "invalidate_resume_snapshot",
        run_id=input.run_id,
        snapshot_external_id=input.snapshot_external_id,
    ):
        TaskRun.update_state_atomic(
            input.run_id,
            remove_keys=["snapshot_external_id", "snapshot_kind", "snapshot_mount_path", "snapshot_expires_at"],
        )
        emit_agent_log(input.run_id, "debug", "Previous session snapshot could not be restored; discarded it")
